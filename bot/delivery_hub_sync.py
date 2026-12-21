"""Mirror new 160/170/180 posts into the 外送 hub channel, without buttons."""
from hashlib import sha256
from html import escape
from urllib.parse import quote
import json
import logging
import re
import threading
import time

import pymysql
import requests
from telebot import apihelper, types

from config.channels import LISTEN_CHANNELS
from db import get_conn
from delivery_age import extract_work_no
from delivery_posts import attendance_publication, permitted_rows, public_person_media
from delivery_staff import DELIVERY_VENUE_IDS
from duty_shift import current_shift_window
from link_registry import url as link_url
from post_navigation import DELIVERY_CHANNEL_ID, channel_keyboard
from price_catalog import current_catalog, delivery_name, format_price
from welcome import DELIVERY_URL

logger = logging.getLogger(__name__)

HUB_CHANNEL_ID = DELIVERY_CHANNEL_ID
HUB_CHANNEL_USERNAME = "qihaogg01"
HUB_CHANNEL_URL = f"https://t.me/{HUB_CHANNEL_USERNAME}"
HUB_VENUE_IDS = (9, 8, 7)
FOOTER_VENUE_ID = 0
FOOTER_LAYOUT_VERSION = 5
LAYOUT_VERSION = 2
# 西港外送总频道停用：不再镜像 160/170/180，也不再挂底。
HUB_AUTOMATION_ENABLED = False
MAX_ALBUM_SIZE = 10
SOURCE_LINK_RE = re.compile(r"(https?://\S+|t\.me/\S+|www\.\S+)", re.I)
SOURCE_USER_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_]{4,}")
SOURCE_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d\s\-()]{6,}\d)(?!\d)")
HUB_VENUE_BUTTONS = {
    9: "160",
    7: "170",
    8: "180",
}
HUB_VENUE_LINK_KEYS = {
    9: "delivery.160",
    8: "delivery.180",
    7: "delivery.170",
}
MINIAPP_VIEW_BUTTON = "小程序查看"
CONTACT_BUTTON = "联系昊天"
MAX_DRAFT_LENGTH = 800
QUIET_SECONDS = 90
STARTUP_DELAY_SECONDS = 120
SEND_GAP_SECONDS = 2
MAX_MEDIA_PER_VENUE = 80
DELIVERY_DURATION = "90分钟"

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS delivery_hub_posts (
    venue_id INT PRIMARY KEY,
    shift_start DATETIME NOT NULL,
    shift_name VARCHAR(16) NOT NULL,
    message_ids JSON NOT NULL,
    content_hash CHAR(64) NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
)
"""
MIRROR_SQL = """
CREATE TABLE IF NOT EXISTS delivery_hub_mirrors (
    source_chat_id BIGINT NOT NULL,
    post_key VARCHAR(80) NOT NULL,
    message_ids JSON NOT NULL,
    due_at DATETIME NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'queued',
    hub_message_ids JSON NULL,
    error VARCHAR(255) NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (source_chat_id, post_key),
    INDEX idx_delivery_hub_mirrors_due (status, due_at)
)
"""
MIRROR_CONTENT_TYPES = frozenset((
    "text", "photo", "video", "document", "audio", "animation",
    "voice", "video_note", "sticker",
))
MIRROR_SINGLE_QUIET_SECONDS = 3
MIRROR_ALBUM_QUIET_SECONDS = 20
SOURCE_FOOTER_MARKERS = ("本频道每日更新", "打开小程序，所有会所实时出勤")

_timers = {}
_timers_lock = threading.Lock()
_publish_lock = threading.Lock()
_mirror_lock = threading.Lock()
_mirror_worker_started = False


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(CREATE_SQL)
            cursor.execute(MIRROR_SQL)
        conn.commit()
    finally:
        conn.close()


def source_chat_ids():
    return frozenset(
        int(chat_id)
        for chat_id, config in LISTEN_CHANNELS.items()
        if config["venue_id"] in DELIVERY_VENUE_IDS
    )


def venue_name(venue_id, catalog=None):
    return delivery_name(catalog or current_catalog(), venue_id)


def venue_price_text(venue_id, catalog=None):
    catalog = catalog or current_catalog()
    price = format_price(catalog["deliveryPrices"][str(venue_id)])
    return f"${price} · {DELIVERY_DURATION}"


def snapshot_units(snapshot):
    units = snapshot.get("units")
    if units is not None:
        return units
    return [
        {
            "kind": "single",
            "code": photo["code"],
            "file_id": photo["file_id"],
            "media_type": photo["media_type"],
            "source_caption": photo.get("source_caption") or "",
        }
        for photo in snapshot.get("photos") or []
    ]


def snapshot_hash(snapshot):
    payload = {
        "layout": LAYOUT_VERSION,
        "venue_id": snapshot["venue_id"],
        "shift_start": snapshot["shift_start"].isoformat(sep=" "),
        "shift_name": snapshot["shift_name"],
        "price": snapshot["price_text"],
        "codes": snapshot["codes"],
        "units": [
            {
                "kind": unit["kind"],
                "code": unit["code"],
                "source_caption": unit.get("source_caption") or "",
                "file_id": unit.get("file_id"),
                "media_type": unit.get("media_type"),
                "items": [
                    {
                        "file_id": item["file_id"],
                        "media_type": item["media_type"],
                    }
                    for item in unit.get("items") or []
                ],
            }
            for unit in snapshot_units(snapshot)
        ],
    }
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def sanitize_source_caption(text):
    cleaned = SOURCE_LINK_RE.sub(" ", text or "")
    cleaned = SOURCE_USER_RE.sub(" ", cleaned)
    cleaned = SOURCE_PHONE_RE.sub(" ", cleaned)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in cleaned.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def group_captions_from_rows(rows):
    captions = {}
    for row in rows:
        group_id = row.get("media_group_id")
        caption = (row.get("caption") or "").strip()
        if group_id and caption and group_id not in captions:
            captions[group_id] = caption
    return captions


def _unit_sort_key(unit):
    return (unit.get("created_at"), unit.get("sort_id") or 0)


def build_publish_units(items, group_captions):
    captioned_groups = {}
    units = []
    for item in items:
        group_id = item.get("media_group_id")
        if group_id and group_id in group_captions:
            captioned_groups.setdefault(group_id, []).append(item)
            continue
        units.append(_single_unit(item, item.get("caption") or ""))
    for group_id, group_items in captioned_groups.items():
        group_items = sorted(group_items, key=lambda row: (row["created_at"], row["id"]))
        people = {row["person_id"] for row in group_items}
        source_caption = group_captions[group_id]
        if len(people) == 1 and 2 <= len(group_items) <= MAX_ALBUM_SIZE:
            first = group_items[0]
            units.append({
                "kind": "album",
                "code": first["code"],
                "source_caption": sanitize_source_caption(source_caption),
                "created_at": first["created_at"],
                "sort_id": first["id"],
                "items": [
                    {
                        "file_id": row["file_id"],
                        "media_type": row["media_type"],
                    }
                    for row in group_items
                ],
            })
            continue
        if len(people) == 1 and len(group_items) > MAX_ALBUM_SIZE:
            for start in range(0, len(group_items), MAX_ALBUM_SIZE):
                chunk = group_items[start:start + MAX_ALBUM_SIZE]
                if len(chunk) == 1:
                    units.append(_single_unit(chunk[0], source_caption))
                    continue
                first = chunk[0]
                units.append({
                    "kind": "album",
                    "code": first["code"],
                    "source_caption": sanitize_source_caption(source_caption),
                    "created_at": first["created_at"],
                    "sort_id": first["id"],
                    "items": [
                        {
                            "file_id": row["file_id"],
                            "media_type": row["media_type"],
                        }
                        for row in chunk
                    ],
                })
            continue
        for item in group_items:
            units.append(_single_unit(item, source_caption or item.get("caption") or ""))
    units.sort(key=_unit_sort_key)
    for unit in units:
        unit.pop("created_at", None)
        unit.pop("sort_id", None)
        unit.pop("person_id", None)
    return units


def _single_unit(item, source_caption):
    return {
        "kind": "single",
        "code": item["code"],
        "file_id": item["file_id"],
        "media_type": item["media_type"],
        "source_caption": sanitize_source_caption(source_caption),
        "created_at": item["created_at"],
        "sort_id": item["id"],
        "person_id": item["person_id"],
    }


def photos_from_units(units):
    photos = []
    for unit in units:
        if unit["kind"] == "album":
            for item in unit["items"]:
                photos.append({
                    "code": unit["code"],
                    "file_id": item["file_id"],
                    "media_type": item["media_type"],
                })
            continue
        photos.append({
            "code": unit["code"],
            "file_id": unit["file_id"],
            "media_type": unit["media_type"],
            "source_caption": unit.get("source_caption") or "",
        })
    return photos


def _person_code(person_id, rows):
    for row in rows:
        code = extract_work_no(row.get("ocr_text"), row.get("caption"))
        if code:
            return code
    return f"档案{person_id}"


def load_snapshot(venue_id, now=None):
    if venue_id not in DELIVERY_VENUE_IDS:
        raise ValueError(f"外送 {venue_id} 不参与外送频道出勤同步")
    shift_start, shift_end, shift_name = current_shift_window(now)
    catalog = current_catalog()
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT m.id, m.person_id, m.message_id, m.channel_id,
                       m.media_group_id, m.media_type, m.caption, m.age,
                       m.ocr_text, m.image_hash, m.created_at, m.archive_only,
                       m.file_id, m.file_unique_id, m.content_sha256, m.ingest_status,
                       p.consent_status, p.deleted_at, p.merged_into_id, p.display_name
                FROM delivery_media m
                LEFT JOIN delivery_people p ON p.id=m.person_id
                WHERE m.venue_id=%s
                ORDER BY m.message_id DESC
                """,
                (venue_id,),
            )
            rows = cursor.fetchall()
    finally:
        conn.close()

    permitted = {row["id"] for row in permitted_rows(rows)}
    grouped = {}
    for row in rows:
        if row["id"] not in permitted or row["person_id"] is None:
            continue
        if row.get("deleted_at") or row.get("merged_into_id") or row.get("consent_status") != "granted":
            continue
        grouped.setdefault(row["person_id"], []).append(row)

    items = []
    seen_files = set()
    for person_id in sorted(grouped):
        media_rows = grouped[person_id]
        media = public_person_media(media_rows)
        if attendance_publication(media_rows, media, shift_start, shift_end) is None:
            continue
        shift_rows = [
            row for row in media_rows
            if row["media_type"] in {"photo", "video"}
            and not row.get("archive_only", False)
            and row.get("ingest_status") in {None, "ready"}
            and shift_start <= row["created_at"] < shift_end
            and row.get("file_id")
        ]
        if not shift_rows:
            continue
        code = _person_code(person_id, shift_rows)
        for row in sorted(shift_rows, key=lambda item: (item["created_at"], item["id"])):
            file_id = str(row["file_id"]).strip()
            if not file_id or file_id in seen_files:
                continue
            seen_files.add(file_id)
            items.append({
                "person_id": person_id,
                "code": code,
                "file_id": file_id,
                "media_type": row["media_type"] if row["media_type"] in {"photo", "video"} else "photo",
                "media_group_id": row.get("media_group_id"),
                "caption": row.get("caption") or "",
                "created_at": row["created_at"],
                "id": row["id"],
            })
            if len(items) >= MAX_MEDIA_PER_VENUE:
                break
        if len(items) >= MAX_MEDIA_PER_VENUE:
            break

    units = build_publish_units(items, group_captions_from_rows(rows))
    photos = photos_from_units(units)
    codes = []
    for unit in units:
        if unit["code"] not in codes:
            codes.append(unit["code"])

    return {
        "venue_id": venue_id,
        "venue_name": venue_name(venue_id, catalog),
        "shift_start": shift_start,
        "shift_end": shift_end,
        "shift_name": shift_name,
        "price_text": venue_price_text(venue_id, catalog),
        "codes": codes,
        "photos": photos,
        "units": units,
    }


def _load_post(venue_id):
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT shift_start, shift_name, message_ids, content_hash "
                "FROM delivery_hub_posts WHERE venue_id = %s",
                (venue_id,),
            )
            row = cursor.fetchone()
    finally:
        conn.close()
    if not row:
        return None
    message_ids = row["message_ids"]
    if isinstance(message_ids, str):
        message_ids = json.loads(message_ids)
    return {
        "shift_start": row["shift_start"],
        "shift_name": row["shift_name"],
        "message_ids": [int(item) for item in (message_ids or [])],
        "content_hash": row["content_hash"],
    }


def _save_post(venue_id, shift_start, shift_name, message_ids, content_hash):
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                REPLACE INTO delivery_hub_posts
                    (venue_id, shift_start, shift_name, message_ids, content_hash)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    venue_id,
                    shift_start,
                    shift_name,
                    json.dumps(list(message_ids)),
                    content_hash,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _delete_post(venue_id):
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM delivery_hub_posts WHERE venue_id = %s", (venue_id,))
        conn.commit()
    finally:
        conn.close()


def _call(bot_method, *args, **kwargs):
    for attempt in range(5):
        try:
            return bot_method(*args, **kwargs)
        except apihelper.ApiTelegramException as exc:
            retry_after = None
            if getattr(exc, "error_code", None) == 429:
                result = getattr(exc, "result_json", None) or {}
                retry_after = (result.get("parameters") or {}).get("retry_after")
            if retry_after is None or attempt == 4:
                raise
            time.sleep(int(retry_after) + 1)
    raise RuntimeError("Telegram 请求重试次数用尽")


def _delete_ids(bot, message_ids):
    failed = []
    for message_id in message_ids:
        try:
            _call(bot.delete_message, HUB_CHANNEL_ID, message_id)
        except apihelper.ApiTelegramException as exc:
            description = str(getattr(exc, "description", "") or exc).lower()
            if "message to delete not found" in description:
                continue
            failed.append(message_id)
            logger.exception("外送频道旧出勤消息删除失败 message_id=%s", message_id)
        except Exception:
            failed.append(message_id)
            logger.exception("外送频道旧出勤消息删除失败 message_id=%s", message_id)
        time.sleep(SEND_GAP_SECONDS)
    return failed


def duty_date_text(snapshot):
    day = snapshot["shift_start"].date()
    return f"{day.year}年{day.month}月{day.day}日{snapshot['shift_name']}出勤"


def system_caption_lines(snapshot, code):
    return [
        f"{escape(snapshot['venue_name'])} {escape(code)}",
        escape(snapshot["price_text"]),
        escape(duty_date_text(snapshot)),
    ]


def media_caption(snapshot, code, source_caption=""):
    lines = []
    source = (source_caption or "").strip()
    if source:
        lines.append(escape(source))
        lines.append("")
    lines.extend(system_caption_lines(snapshot, code))
    return "\n".join(lines)[:1024]


def album_followup_text(snapshot, code, source_caption=""):
    lines = []
    source = (source_caption or "").strip()
    if source:
        lines.append(escape(source))
        lines.append("")
    lines.extend(system_caption_lines(snapshot, code))
    return "\n".join(lines)[:4096]


def venue_jump_url(message_id):
    return f"{HUB_CHANNEL_URL}/{int(message_id)}"


def person_draft(snapshot, code, message_id=None):
    lines = [
        f"预约{code}",
        f"外送：{snapshot['venue_name']}",
        f"班次：{snapshot['shift_name']}",
        f"价格：{snapshot['price_text']}",
    ]
    if message_id:
        lines.append(f"照片链接：{venue_jump_url(message_id)}")
    text = "\n".join(lines)
    return "".join(list(text)[:MAX_DRAFT_LENGTH])


def contact_button_url(snapshot, code, message_id=None):
    return f"{link_url('contact.haotian')}?text={quote(person_draft(snapshot, code, message_id))}"


def photo_keyboard(snapshot, code, message_id=None):
    markup = types.InlineKeyboardMarkup()
    markup.row(
        types.InlineKeyboardButton(MINIAPP_VIEW_BUTTON, url=DELIVERY_URL),
        types.InlineKeyboardButton(CONTACT_BUTTON, url=contact_button_url(snapshot, code, message_id)),
    )
    return markup


def _send_one_media(bot, snapshot, item):
    markup = photo_keyboard(snapshot, item["code"])
    sender = bot.send_video if item["media_type"] == "video" else bot.send_photo
    sent = _call(
        sender,
        HUB_CHANNEL_ID,
        item["file_id"],
        caption=media_caption(snapshot, item["code"], item.get("source_caption") or ""),
        parse_mode="HTML",
        disable_notification=True,
        reply_markup=markup,
    )
    try:
        _call(
            bot.edit_message_reply_markup,
            HUB_CHANNEL_ID,
            sent.message_id,
            reply_markup=photo_keyboard(snapshot, item["code"], sent.message_id),
        )
    except Exception:
        logger.exception("外送频道照片按钮补链失败 message_id=%s", sent.message_id)
    return sent.message_id


def _album_input(item):
    media_cls = types.InputMediaVideo if item["media_type"] == "video" else types.InputMediaPhoto
    return media_cls(item["file_id"])


def _send_album_unit(bot, snapshot, unit):
    album = [_album_input(item) for item in unit["items"]]
    sent = _call(
        bot.send_media_group,
        HUB_CHANNEL_ID,
        album,
        disable_notification=True,
    )
    if not sent or len(sent) != len(album):
        raise RuntimeError("外送频道媒体组发送不完整")
    message_ids = [message.message_id for message in sent]
    followup = _call(
        bot.send_message,
        HUB_CHANNEL_ID,
        album_followup_text(snapshot, unit["code"], unit.get("source_caption") or ""),
        parse_mode="HTML",
        disable_web_page_preview=True,
        disable_notification=True,
        reply_markup=photo_keyboard(snapshot, unit["code"], message_ids[0]),
    )
    message_ids.append(followup.message_id)
    return message_ids


def _send_photos(bot, snapshot):
    message_ids = []
    for unit in snapshot_units(snapshot):
        if unit["kind"] == "album":
            message_ids.extend(_send_album_unit(bot, snapshot, unit))
        else:
            message_ids.append(_send_one_media(bot, snapshot, unit))
        time.sleep(SEND_GAP_SECONDS)
    return message_ids


def venue_first_links():
    links = []
    for venue_id in HUB_VENUE_IDS:
        post = _load_post(venue_id)
        message_ids = (post or {}).get("message_ids") or []
        if not message_ids:
            continue
        links.append((venue_id, int(message_ids[0])))
    return links


def footer_text(now=None):
    shift_start, _, shift_name = current_shift_window(now)
    day = shift_start.date()
    return (
        f"以上是西港{day.year}年{day.month}月{day.day}日{shift_name}出勤妹妹所有信息，"
        "如有喜欢的妹妹私我了解详情，获取更多优惠"
    )


def footer_keyboard(links=None):
    markup = types.InlineKeyboardMarkup()
    row = []
    for venue_id in HUB_VENUE_IDS:
        label = HUB_VENUE_BUTTONS.get(venue_id) or str(venue_id)
        link_key = HUB_VENUE_LINK_KEYS.get(venue_id)
        if not link_key:
            raise ValueError(f"外送 {venue_id} 缺少频道链接")
        row.append(types.InlineKeyboardButton(label, url=link_url(link_key)))
        if len(row) == 3:
            markup.row(*row)
            row = []
    if row:
        markup.row(*row)
    for nav_row in channel_keyboard().keyboard:
        markup.row(*nav_row)
    rows = markup.keyboard
    rows[2][0].text = "吉隆坡外送"
    rows[2][0].url = link_url("activity")
    rows[3][1].text = "返回导航"
    rows[3][1].url = link_url("nav.home")
    rows[3][1].style = "primary"
    return markup


def footer_hash(links=None, text=None):
    payload = {
        "layout": FOOTER_LAYOUT_VERSION,
        "text": footer_text() if text is None else text,
        "channels": [
            {"venue_id": venue_id, "url": link_url(HUB_VENUE_LINK_KEYS[venue_id])}
            for venue_id in HUB_VENUE_IDS
        ],
        "nav": link_url("nav.home"),
    }
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _pin_footer(bot, message_id):
    if not message_id:
        return
    try:
        _call(bot.pin_chat_message, HUB_CHANNEL_ID, int(message_id), disable_notification=True)
    except Exception:
        logger.exception("外送频道挂底置顶失败 message_id=%s", message_id)


def _unpin_footer(bot, message_id):
    if not message_id:
        return
    try:
        _call(bot.unpin_chat_message, HUB_CHANNEL_ID, message_id=int(message_id))
    except Exception:
        logger.warning("外送频道旧挂底取消置顶失败 message_id=%s", message_id)


def clear_footer(bot):
    previous = _load_post(FOOTER_VENUE_ID)
    if not previous:
        return []
    leftover = _delete_ids(bot, previous.get("message_ids") or [])
    if leftover:
        _save_post(
            FOOTER_VENUE_ID,
            previous["shift_start"],
            previous["shift_name"],
            leftover,
            previous.get("content_hash"),
        )
        return leftover
    _delete_post(FOOTER_VENUE_ID)
    logger.info("外送频道挂底已清理")
    return []


def _clear_footer_later(bot):
    try:
        clear_footer(bot)
    except Exception:
        logger.exception("外送频道挂底清理失败")


def _skip_pending_mirrors():
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE delivery_hub_mirrors SET status='skipped',"
                " error='Delivery hub automation disabled'"
                " WHERE status IN ('queued','sending')"
            )
        conn.commit()
    finally:
        conn.close()


def _refresh_footer_now(bot, force=False):
    text = footer_text()
    content_hash = footer_hash(text=text)
    with _publish_lock:
        previous = _load_post(FOOTER_VENUE_ID)
        if (
            not force
            and previous
            and previous.get("content_hash") == content_hash
            and previous.get("message_ids")
        ):
            _pin_footer(bot, previous["message_ids"][-1])
            return previous["message_ids"]
        sent = _call(
            bot.send_message,
            HUB_CHANNEL_ID,
            text,
            disable_web_page_preview=True,
            disable_notification=True,
            reply_markup=footer_keyboard(),
        )
        shift_start, _, shift_name = current_shift_window()
        _save_post(
            FOOTER_VENUE_ID,
            shift_start,
            shift_name,
            [sent.message_id],
            content_hash,
        )
        old_ids = (previous or {}).get("message_ids") or []
        for old_id in old_ids:
            _unpin_footer(bot, old_id)
        leftover = _delete_ids(bot, old_ids) if old_ids else []
        _pin_footer(bot, sent.message_id)
        if leftover:
            _save_post(
                FOOTER_VENUE_ID,
                shift_start,
                shift_name,
                leftover + [sent.message_id],
                content_hash,
            )
        logger.info("外送频道挂底已更新 message_id=%s", sent.message_id)
        time.sleep(SEND_GAP_SECONDS)
        return [sent.message_id]


def refresh_footer(bot, force=False):
    if not HUB_AUTOMATION_ENABLED:
        return clear_footer(bot)
    try:
        return _refresh_footer_now(bot, force=force)
    except Exception:
        logger.exception("外送频道挂底刷新失败")
        return None


def publish_venue(bot, venue_id, now=None):
    if not HUB_AUTOMATION_ENABLED:
        return None
    if venue_id not in HUB_VENUE_IDS:
        return None
    snapshot = load_snapshot(venue_id, now=now)
    content_hash = snapshot_hash(snapshot)
    previous = _load_post(venue_id)
    if previous and previous.get("content_hash") == content_hash and previous.get("message_ids"):
        logger.info("外送频道出勤未变化 venue=%s", venue_id)
        refresh_footer(bot)
        return previous["message_ids"]
    if not snapshot_units(snapshot):
        if previous:
            leftover = _delete_ids(bot, previous.get("message_ids") or [])
            if leftover:
                _save_post(
                    venue_id,
                    previous["shift_start"],
                    previous["shift_name"],
                    leftover,
                    previous.get("content_hash"),
                )
            else:
                _delete_post(venue_id)
        refresh_footer(bot, force=True)
        return []

    new_ids = []
    with _publish_lock:
        try:
            new_ids.extend(_send_photos(bot, snapshot))
            _save_post(
                venue_id,
                snapshot["shift_start"],
                snapshot["shift_name"],
                new_ids,
                content_hash,
            )
        except (
            apihelper.ApiTelegramException,
            pymysql.MySQLError,
            requests.RequestException,
            RuntimeError,
            ValueError,
            OSError,
        ):
            logger.exception("外送频道出勤同步失败 venue=%s", venue_id)
            if new_ids:
                _delete_ids(bot, new_ids)
            return None
        old_ids = (previous or {}).get("message_ids") or []
        leftover = _delete_ids(bot, old_ids) if old_ids else []
        if leftover:
            _save_post(
                venue_id,
                snapshot["shift_start"],
                snapshot["shift_name"],
                leftover + new_ids,
                content_hash,
            )
    logger.info(
        "外送频道出勤已同步 venue=%s codes=%s photos=%s units=%s messages=%s",
        venue_id,
        len(snapshot["codes"]),
        len(snapshot["photos"]),
        len(snapshot_units(snapshot)),
        len(new_ids),
    )
    refresh_footer(bot, force=True)
    return new_ids


def schedule_venue(bot, venue_id, delay=QUIET_SECONDS):
    return


def schedule_all(bot, delay=STARTUP_DELAY_SECONDS):
    if not HUB_AUTOMATION_ENABLED:
        _skip_pending_mirrors()
        timer = threading.Timer(delay, lambda: _clear_footer_later(bot))
        timer.daemon = True
        timer.start()
        return
    start_mirror_worker(bot)
    timer = threading.Timer(delay, lambda: refresh_footer(bot, force=True))
    timer.daemon = True
    timer.start()


def _fire(bot, venue_id):
    with _timers_lock:
        _timers.pop(venue_id, None)
    try:
        publish_venue(bot, venue_id)
    except Exception:
        logger.exception("外送频道出勤定时同步失败 venue=%s", venue_id)


def _json_ids(value):
    if isinstance(value, str):
        value = json.loads(value)
    return [int(item) for item in (value or [])]


def _is_source_footer(message):
    text = (getattr(message, "text", None) or getattr(message, "caption", None) or "")
    if any(marker in text for marker in SOURCE_FOOTER_MARKERS):
        return True
    try:
        from footer import _get_last
        last = _get_last(message.chat.id)
    except Exception:
        logger.exception("读取外送原频道挂底失败 chat=%s", message.chat.id)
        return False
    return bool(last) and int(last) == int(message.message_id)


def enqueue_source_post(message):
    if not HUB_AUTOMATION_ENABLED:
        return False
    chat_id = int(message.chat.id)
    if chat_id not in source_chat_ids():
        return False
    content_type = getattr(message, "content_type", None)
    if content_type not in MIRROR_CONTENT_TYPES:
        return False
    author = getattr(message, "from_user", None)
    if author and getattr(author, "is_bot", False):
        return False
    if _is_source_footer(message):
        return False
    album = getattr(message, "media_group_id", None)
    post_key = f"album:{album}" if album else f"message:{int(message.message_id)}"
    delay = MIRROR_ALBUM_QUIET_SECONDS if album else MIRROR_SINGLE_QUIET_SECONDS
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT message_ids, status FROM delivery_hub_mirrors"
                " WHERE source_chat_id=%s AND post_key=%s",
                (chat_id, post_key),
            )
            row = cursor.fetchone()
            if row and row["status"] in {"done", "sending", "uncertain"}:
                return False
            ids = _json_ids(row["message_ids"]) if row else []
            if int(message.message_id) not in ids:
                ids.append(int(message.message_id))
            ids.sort()
            cursor.execute(
                """
                INSERT INTO delivery_hub_mirrors
                    (source_chat_id, post_key, message_ids, due_at, status)
                VALUES (%s, %s, %s, DATE_ADD(NOW(), INTERVAL %s SECOND), 'queued')
                ON DUPLICATE KEY UPDATE
                    message_ids=VALUES(message_ids),
                    due_at=IF(status='queued', VALUES(due_at), due_at),
                    status=IF(status='queued', 'queued', status)
                """,
                (chat_id, post_key, json.dumps(ids), delay),
            )
        conn.commit()
    finally:
        conn.close()
    return True


def recover_mirrors():
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE delivery_hub_mirrors SET status='uncertain',"
                " error='Interrupted during hub mirror; inspect target manually'"
                " WHERE status='sending'"
            )
        conn.commit()
    finally:
        conn.close()


def _load_due_mirrors():
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT source_chat_id, post_key, message_ids, status"
                " FROM delivery_hub_mirrors"
                " WHERE status='queued' AND due_at<=NOW()"
                " ORDER BY due_at, source_chat_id, post_key"
                " LIMIT 10"
            )
            return cursor.fetchall()
    finally:
        conn.close()


def _update_mirror(source_chat_id, post_key, status, *, hub_message_ids=None, error=None):
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE delivery_hub_mirrors"
                " SET status=%s, hub_message_ids=%s, error=%s"
                " WHERE source_chat_id=%s AND post_key=%s",
                (
                    status,
                    json.dumps(list(hub_message_ids)) if hub_message_ids is not None else None,
                    error,
                    source_chat_id,
                    post_key,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _copy_source_post(bot, source_chat_id, message_ids):
    if len(message_ids) == 1:
        sent = _call(
            bot.copy_message,
            HUB_CHANNEL_ID,
            source_chat_id,
            message_ids[0],
            disable_notification=True,
        )
        return [int(sent.message_id)]
    sent = _call(
        bot.copy_messages,
        HUB_CHANNEL_ID,
        source_chat_id,
        message_ids,
        disable_notification=True,
    )
    if not sent or len(sent) != len(message_ids):
        raise RuntimeError("外送频道原样同步媒体组不完整")
    return [int(item.message_id) for item in sent]


def process_due_mirrors(bot):
    if not HUB_AUTOMATION_ENABLED:
        _skip_pending_mirrors()
        return 0
    processed = 0
    with _mirror_lock:
        for row in _load_due_mirrors():
            source_chat_id = int(row["source_chat_id"])
            post_key = row["post_key"]
            message_ids = _json_ids(row["message_ids"])
            _update_mirror(source_chat_id, post_key, "sending")
            try:
                hub_ids = _copy_source_post(bot, source_chat_id, message_ids)
            except Exception:
                _update_mirror(
                    source_chat_id,
                    post_key,
                    "uncertain",
                    error="Hub mirror outcome unknown; inspect target before retrying",
                )
                logger.exception(
                    "外送频道原样同步结果不明 source=%s key=%s; not resent",
                    source_chat_id,
                    post_key,
                )
                continue
            _update_mirror(source_chat_id, post_key, "done", hub_message_ids=hub_ids)
            logger.info(
                "外送频道已原样同步 source=%s key=%s hub=%s",
                source_chat_id,
                post_key,
                hub_ids,
            )
            processed += 1
            time.sleep(SEND_GAP_SECONDS)
            refresh_footer(bot, force=True)
    return processed


def start_mirror_worker(bot):
    global _mirror_worker_started
    if _mirror_worker_started:
        return
    recover_mirrors()
    _mirror_worker_started = True

    def run():
        last_shift = None
        while True:
            try:
                process_due_mirrors(bot)
                shift_start, _, shift_name = current_shift_window()
                shift_key = (shift_start, shift_name)
                if last_shift is not None and shift_key != last_shift:
                    refresh_footer(bot)
                last_shift = shift_key
            except Exception:
                logger.exception("外送频道原样同步队列不可用")
            time.sleep(2)

    threading.Thread(target=run, daemon=True, name="delivery-hub-mirror").start()
    logger.warning("Delivery hub mirror READY: copy new source posts without buttons")
