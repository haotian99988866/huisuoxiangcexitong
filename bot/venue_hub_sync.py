"""Sync current-shift venue attendance and public photos into the 会所 hub channel."""
from hashlib import sha256
from html import escape
from urllib.parse import quote
import json
import logging
import threading
import time

import pymysql
import requests
from telebot import apihelper, types

from config.channels import LISTEN_CHANNELS
from db import get_conn
from duty_shift import SHIFT_VENUE_IDS, current_shift_window
from link_registry import url as link_url
from post_navigation import VENUE_CHANNEL_ID
from welcome import VENUE_URL
from price_catalog import current_catalog, format_price
from staff_archive import listing as staff_listing
from venue_pricing import mingxi_board_price_suffix, resolve_mingxi_board_name
from venue_status import ensure_tables as ensure_venue_status_tables

logger = logging.getLogger(__name__)

HUB_CHANNEL_ID = VENUE_CHANNEL_ID
HUB_CHANNEL_USERNAME = "wnshs01"
HUB_CHANNEL_URL = f"https://t.me/{HUB_CHANNEL_USERNAME}"
HUB_CANDIDATE_IDS = tuple(sorted(SHIFT_VENUE_IDS))
HUB_MARKER = "【会所出勤】"
FOOTER_VENUE_ID = 0
FOOTER_LAYOUT_VERSION = 1
LAYOUT_VERSION = 4
MASSAGE_LAYOUT_VERSION = 9
HUB_VENUE_BUTTONS = {
    1: "名玺按摩",
    2: "名玺选妃",
    4: "大浪会所",
    6: "帝豪会所",
}
MASSAGE_SHORT_TAG = "名玺按摩"
HUB_FIXED_TAGS = ("西港会所", "名玺昊天")
PRICE_MEDIA_VENUE_IDS = frozenset({1})
MINIAPP_VIEW_BUTTON = "小程序查看"
CONTACT_BUTTON = "联系昊天"
MAX_DRAFT_LENGTH = 800
QUIET_SECONDS = 90
STARTUP_DELAY_SECONDS = 20
SEND_GAP_SECONDS = 2
MAX_PHOTOS_PER_VENUE = 80

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS venue_hub_posts (
    venue_id INT PRIMARY KEY,
    shift_start DATETIME NOT NULL,
    shift_name VARCHAR(16) NOT NULL,
    message_ids JSON NOT NULL,
    content_hash CHAR(64) NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
)
"""

VENUE_NAMES = {
    config["venue_id"]: config["venue_name"]
    for config in LISTEN_CHANNELS.values()
    if config["venue_id"] in SHIFT_VENUE_IDS
}

_timers = {}
_timers_lock = threading.Lock()
_publish_lock = threading.Lock()


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(CREATE_SQL)
        conn.commit()
    finally:
        conn.close()
    ensure_venue_status_tables()


def is_hub_text(text):
    value = str(text or "")
    return value.startswith(HUB_MARKER) or value == footer_text()


def venue_name(venue_id):
    return VENUE_NAMES.get(venue_id, f"会所{venue_id}")


def paused_venue_ids():
    try:
        ensure_venue_status_tables()
        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT venue_id FROM venue_operational_status WHERE status = 'paused'"
                )
                return {int(row["venue_id"]) for row in cursor.fetchall()}
        finally:
            conn.close()
    except pymysql.MySQLError:
        logger.exception("读取会所营业状态失败，按五象暂停处理")
        return {5}


def hub_venue_ids():
    paused = paused_venue_ids()
    return tuple(venue_id for venue_id in HUB_CANDIDATE_IDS if venue_id not in paused)


def header_text(snapshot):
    date_text = snapshot["shift_start"].date().isoformat()
    lines = [
        HUB_MARKER,
        f"{escape(snapshot['venue_name'])} · {escape(snapshot['shift_name'])} · {date_text}",
        "",
    ]
    sections = snapshot.get("sections") or []
    codes = snapshot["codes"]
    if not codes:
        lines.append("当前班次暂无公开出勤人员。")
        return "\n".join(lines)

    lines.append(f"出勤 {len(codes)} 人")
    if sections:
        for section in sections:
            title = escape(section["title"])
            detail = str(section.get("detail") or "").strip()
            heading = f"<b>{title}</b>"
            if detail:
                heading += f"  {escape(detail)}"
            lines.extend(["", heading])
            for item in section.get("items") or []:
                lines.append(escape(item))
            section_codes = [escape(code) for code in section.get("codes") or []]
            if section_codes:
                lines.append("  ".join(section_codes))
    else:
        lines.append("  ".join(escape(code) for code in codes))
    lines.extend(["", "照片按工号发在下方，可在本频道直接查看。"])
    return "\n".join(lines)


def snapshot_hash(snapshot):
    payload = {
        "layout": MASSAGE_LAYOUT_VERSION if snapshot["venue_id"] in PRICE_MEDIA_VENUE_IDS else LAYOUT_VERSION,
        "venue_id": snapshot["venue_id"],
        "shift_start": snapshot["shift_start"].isoformat(sep=" "),
        "shift_name": snapshot["shift_name"],
        "codes": snapshot["codes"],
        "sections": snapshot.get("sections") or [],
        "photos": [
            {
                "code": photo["code"],
                "file_id": photo["file_id"],
                "media_type": photo["media_type"],
            }
            for photo in snapshot["photos"]
        ],
    }
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def load_snapshot(venue_id, now=None):
    if venue_id not in SHIFT_VENUE_IDS:
        raise ValueError(f"会所 {venue_id} 不参与会所频道出勤同步")
    shift_start, shift_end, shift_name = current_shift_window(now)
    if venue_id in {4, 5, 6}:
        codes, photos = _archive_duty_snapshot(venue_id, shift_start, shift_end)
    else:
        codes, photos = _roster_photo_snapshot(venue_id, shift_start, shift_end)
    if venue_id == 1:
        codes, photos, _sections = _normalize_massage_codes(codes, photos, [])
    sections = _price_sections(venue_id, codes, shift_start, shift_end, shift_name)
    if venue_id == 1:
        _codes, _photos, sections = _normalize_massage_codes([], [], sections)
    return {
        "venue_id": venue_id,
        "venue_name": venue_name(venue_id),
        "shift_start": shift_start,
        "shift_end": shift_end,
        "shift_name": shift_name,
        "codes": codes,
        "sections": sections,
        "photos": photos[:MAX_PHOTOS_PER_VENUE],
    }


def _normalize_massage_code(code):
    value = str(code or "").strip()
    if value.isdigit() and len(value) <= 3:
        return value.zfill(3)
    return value


def _normalize_massage_codes(codes, photos, sections):
    normalized_codes = []
    for code in codes:
        value = _normalize_massage_code(code)
        if value and value not in normalized_codes:
            normalized_codes.append(value)
    normalized_photos = []
    seen_files = set()
    for photo in photos:
        file_id = photo["file_id"]
        if file_id in seen_files:
            continue
        seen_files.add(file_id)
        normalized_photos.append({**photo, "code": _normalize_massage_code(photo["code"])})
    normalized_sections = []
    for section in sections:
        section_codes = []
        for code in section.get("codes") or []:
            value = _normalize_massage_code(code)
            if value and value not in section_codes:
                section_codes.append(value)
        normalized_sections.append({**section, "codes": section_codes})
    return normalized_codes, normalized_photos, normalized_sections


def _price_sections(venue_id, codes, shift_start, shift_end, shift_name):
    if not codes:
        return []
    if venue_id == 1:
        return _massage_sections(codes, shift_start, shift_end)
    if venue_id == 2:
        return _mingxi_sections(codes, shift_start, shift_end)
    if venue_id in {4, 5, 6}:
        return _club_sections(venue_id)
    return []


def _massage_sections(codes, shift_start, shift_end):
    allowed = {_normalize_massage_code(code) for code in codes}
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT duty_date
                FROM attendance_daily
                WHERE venue_id = 1 AND created_at >= %s AND created_at < %s
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (shift_start, shift_end),
            )
            attendance = cursor.fetchone()
            duty_date = attendance["duty_date"] if attendance else shift_start.date()
            cursor.execute(
                """
                SELECT si.category_name, si.name, si.price, si.duration,
                       GROUP_CONCAT(DISTINCT st.technician_code ORDER BY st.technician_code) AS codes
                FROM service_items si
                LEFT JOIN service_item_technicians st
                  ON st.service_item_id = si.id AND st.duty_date = %s
                WHERE si.venue_id = 1
                GROUP BY si.id
                ORDER BY si.sort_order, si.id
                """,
                (duty_date,),
            )
            services = cursor.fetchall()
    finally:
        conn.close()

    sections = []
    categorized = set()
    for service in services:
        service_codes = []
        for raw_code in (service["codes"] or "").split(","):
            code = _normalize_massage_code(raw_code)
            if code and code in allowed and code not in service_codes:
                service_codes.append(code)
        if not service_codes:
            continue
        categorized.update(service_codes)
        price = format_price(service["price"]) if service["price"] is not None else "价格待确认"
        duration = service["duration"] or "时长待确认"
        sections.append({
            "title": service["category_name"] or "服务项目",
            "service_name": service["name"] or "服务项目",
            "price": price,
            "duration": duration,
            "detail": f"{price}美元｜{duration}",
            "items": [f"{service['name']}｜{price}美元｜{duration}"],
            "codes": service_codes,
        })
    leftover = [code for code in codes if code not in categorized]
    if leftover:
        sections.append({
            "title": "待分项",
            "service_name": "待分项",
            "price": "",
            "duration": "",
            "detail": "",
            "items": [],
            "codes": leftover,
        })
    return sections


def _mingxi_sections(codes, shift_start, shift_end):
    allowed = set(codes)
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT duty_date
                FROM attendance_daily
                WHERE venue_id = 2 AND created_at >= %s AND created_at < %s
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (shift_start, shift_end),
            )
            attendance = cursor.fetchone()
            duty_date = attendance["duty_date"] if attendance else shift_start.date()
            cursor.execute(
                """
                SELECT group_type, group_name, technician_codes
                FROM attendance_groups
                WHERE venue_id = 2 AND duty_date = %s
                ORDER BY sort_order, id
                """,
                (duty_date,),
            )
            groups = cursor.fetchall()
    finally:
        conn.close()

    catalog = current_catalog()
    sections = []
    grouped = set()
    for group in groups:
        if group.get("group_type") not in {None, "roster"}:
            continue
        group_codes = [
            code.strip()
            for code in (group.get("technician_codes") or "").split(",")
            if code.strip() and code.strip() in allowed
        ]
        if not group_codes:
            continue
        grouped.update(group_codes)
        board = resolve_mingxi_board_name(group.get("group_name")) or (group.get("group_name") or "名单")
        sections.append({
            "title": board,
            "detail": _mingxi_price_detail(board, catalog),
            "items": [],
            "codes": group_codes,
        })
    leftover = [code for code in codes if code not in grouped]
    if leftover:
        sections.append({
            "title": "出勤名单",
            "detail": "",
            "items": [],
            "codes": leftover,
        })
    if not sections:
        sections.append({
            "title": "出勤名单",
            "detail": "",
            "items": [],
            "codes": list(codes),
        })
    return sections


def _mingxi_price_detail(board, catalog):
    suffix = mingxi_board_price_suffix(board, catalog).lstrip(" ·")
    if not suffix:
        return "价格待确认"
    parts = []
    for item in catalog.get("mingxiBoardPrices") or []:
        if item.get("board") != resolve_mingxi_board_name(board):
            continue
        if item.get("half") is not None:
            parts.append(f"半价${format_price(item['half'])} · 45分钟")
        if item.get("member") is not None:
            parts.append(f"会员${format_price(item['member'])} · 90分钟")
        break
    return "  ".join(parts) if parts else suffix


def _club_sections(venue_id):
    members = staff_listing({"venue_id": venue_id, "mode": "duty"})["members"]
    grouped = {}
    for member in members:
        code = str(member.get("code") or "").strip()
        if not code:
            continue
        group_name = str(member.get("group_name") or "类别待确认")
        grouped.setdefault(group_name, []).append(member)
    sections = []
    for group_name, group_members in grouped.items():
        labels = set()
        codes = []
        for member in group_members:
            codes.append(str(member["code"]).strip())
            if member.get("price_usd") is None:
                labels.add("价格待确认")
            else:
                detail = str(member.get("price_detail") or "")
                duration = detail.rsplit(" · ", 1)[-1] if detail.endswith("分钟") else "时长待确认"
                labels.add(f"${member['price_usd']} · {duration}")
        detail = next(iter(labels)) if len(labels) == 1 else "价格请咨询"
        sections.append({
            "title": group_name,
            "detail": detail,
            "items": [],
            "codes": codes,
        })
    return sections


def _roster_photo_snapshot(venue_id, shift_start, shift_end):
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT technician_codes
                FROM attendance_daily
                WHERE venue_id = %s AND created_at >= %s AND created_at < %s
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (venue_id, shift_start, shift_end),
            )
            attendance = cursor.fetchone()
            codes = [
                code.strip()
                for code in ((attendance or {}).get("technician_codes") or "").split(",")
                if code.strip()
            ]
            cursor.execute(
                """
                SELECT technician_code, file_id
                FROM technician_photos
                WHERE venue_id = %s
                      AND status = 'matched'
                      AND technician_code IS NOT NULL
                      AND file_id IS NOT NULL
                      AND created_at >= %s AND created_at < %s
                ORDER BY technician_code, id
                """,
                (venue_id, shift_start, shift_end),
            )
            rows = cursor.fetchall()
            blocked = _blocked_codes(cursor, venue_id)
    finally:
        conn.close()

    photos = []
    seen_files = set()
    photo_codes = []
    for row in rows:
        code = str(row["technician_code"] or "").strip()
        file_id = str(row["file_id"] or "").strip()
        if not code or not file_id or code in blocked or file_id in seen_files:
            continue
        seen_files.add(file_id)
        photo_codes.append(code)
        photos.append({"code": code, "file_id": file_id, "media_type": "photo"})
    for code in photo_codes:
        if code not in codes and code not in blocked:
            codes.append(code)
    codes = [code for code in codes if code not in blocked]
    allowed = set(codes)
    photos = [photo for photo in photos if photo["code"] in allowed]
    return codes, photos


def _archive_duty_snapshot(venue_id, shift_start, shift_end):
    members = staff_listing({"venue_id": venue_id, "mode": "duty"})["members"]
    codes = []
    staff_ids = []
    id_to_code = {}
    for member in members:
        code = str(member.get("code") or "").strip()
        staff_id = member.get("id")
        if not code or type(staff_id) is not int:
            continue
        if code not in codes:
            codes.append(code)
        staff_ids.append(staff_id)
        id_to_code[staff_id] = code
    if not staff_ids:
        return codes, []

    placeholders = ",".join(["%s"] * len(staff_ids))
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT staff_id, file_id, media_type
                FROM staff_photos
                WHERE staff_id IN ({placeholders})
                      AND last_seen >= %s AND last_seen < %s
                      AND file_id IS NOT NULL
                ORDER BY staff_id, last_seen, id
                """,
                (*staff_ids, shift_start, shift_end),
            )
            rows = cursor.fetchall()
    finally:
        conn.close()

    photos = []
    seen_files = set()
    for row in rows:
        code = id_to_code.get(row["staff_id"])
        file_id = str(row["file_id"] or "").strip()
        media_type = row.get("media_type") or "photo"
        if media_type not in {"photo", "video"}:
            media_type = "photo"
        if not code or not file_id or file_id in seen_files:
            continue
        seen_files.add(file_id)
        photos.append({"code": code, "file_id": file_id, "media_type": media_type})
    photos.sort(key=lambda photo: (codes.index(photo["code"]) if photo["code"] in codes else 999, photo["code"]))
    return codes, photos


def _blocked_codes(cursor, venue_id):
    cursor.execute(
        """
        SELECT s.code
        FROM staff_slots s
        JOIN staff_members m ON m.id = s.staff_id
        WHERE s.venue_id = %s
              AND (m.blocked = 1 OR m.deleted_at IS NOT NULL OR m.ended_at IS NOT NULL)
        """,
        (venue_id,),
    )
    return {str(row["code"]).strip() for row in cursor.fetchall() if str(row["code"]).strip()}


def _load_post(venue_id):
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT shift_start, shift_name, message_ids, content_hash "
                "FROM venue_hub_posts WHERE venue_id = %s",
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
                REPLACE INTO venue_hub_posts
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
            cursor.execute("DELETE FROM venue_hub_posts WHERE venue_id = %s", (venue_id,))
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
        except Exception:
            failed.append(message_id)
            logger.exception("会所频道旧出勤消息删除失败 message_id=%s", message_id)
        time.sleep(SEND_GAP_SECONDS)
    return failed


def _send_header(bot, text, reply_markup=None):
    sent = _call(
        bot.send_message,
        HUB_CHANNEL_ID,
        text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        disable_notification=True,
        reply_markup=reply_markup,
    )
    return [sent.message_id]


def duty_date_text(snapshot):
    day = snapshot["shift_start"].date()
    return f"{day.year}年{day.month}月{day.day}日{snapshot['shift_name']}出勤"


def _media_caption(snapshot, code):
    if snapshot.get("venue_id") == 1:
        return massage_photo_caption(snapshot, code)
    lines = [f"{escape(snapshot['venue_name'])} {escape(code)}"]
    section = _code_section(snapshot, code)
    title = str(section.get("title") or "").strip()
    detail = str(section.get("detail") or "").strip()
    if title:
        lines.append(escape(title))
    if detail:
        lines.append(escape(detail))
    for item in section.get("items") or []:
        if item:
            lines.append(escape(str(item)))
    lines.append(escape(duty_date_text(snapshot)))
    return "\n".join(lines)[:1024]


def venue_jump_url(message_id):
    return f"{HUB_CHANNEL_URL}/{int(message_id)}"


def _code_section(snapshot, code):
    for section in snapshot.get("sections") or []:
        if code in (section.get("codes") or []):
            return section
    return {}


def massage_code_services(snapshot, code):
    services = []
    for section in snapshot.get("sections") or []:
        if code not in (section.get("codes") or []):
            continue
        if section.get("title") == "待分项":
            continue
        name = section.get("service_name") or section.get("title") or "服务项目"
        price = section.get("price") or "价格待确认"
        duration = section.get("duration") or "时长待确认"
        category = section.get("title") or ""
        line = f"{name}｜{price}美元｜{duration}"
        if category:
            line = f"{category} {line}"
        if line not in services:
            services.append(line)
    return services


def girl_draft(snapshot, code, message_id=None):
    lines = [
        f"预约工号{code}",
        f"会所：{snapshot['venue_name']}",
        f"班次：{snapshot['shift_name']}",
    ]
    services = massage_code_services(snapshot, code) if snapshot.get("venue_id") == 1 else []
    if services:
        lines.append("服务：")
        lines.extend(services)
    else:
        section = _code_section(snapshot, code)
        title = str(section.get("title") or "").strip()
        detail = str(section.get("detail") or "").strip()
        if title:
            lines.append(f"类别：{title}")
        if detail:
            lines.append(f"价格：{detail}")
        for item in section.get("items") or []:
            if item:
                lines.append(str(item))
    if message_id:
        lines.append(f"照片链接：{venue_jump_url(message_id)}")
    text = "\n".join(lines)
    return "".join(list(text)[:MAX_DRAFT_LENGTH])


def contact_button_url(snapshot, code, message_id=None):
    return f"{link_url('contact.haotian')}?text={quote(girl_draft(snapshot, code, message_id))}"


def photo_keyboard(snapshot, code, message_id=None):
    markup = types.InlineKeyboardMarkup()
    markup.row(
        types.InlineKeyboardButton(MINIAPP_VIEW_BUTTON, url=VENUE_URL),
        types.InlineKeyboardButton(CONTACT_BUTTON, url=contact_button_url(snapshot, code, message_id)),
    )
    return markup


def massage_photo_codes(snapshot):
    grouped = _photos_by_code(snapshot)
    return [code for code in snapshot["codes"] if grouped.get(code)]


def massage_duty_date_text(snapshot):
    return duty_date_text(snapshot)


def massage_tag_line():
    tags = [MASSAGE_SHORT_TAG, *HUB_FIXED_TAGS]
    return " ".join(f"#{tag}" for tag in tags)


def massage_photo_caption(snapshot, code):
    lines = [f"{escape(snapshot['venue_name'])} {escape(code)}"]
    services = massage_code_services(snapshot, code)
    if services:
        lines.extend(escape(item) for item in services)
    else:
        lines.append("服务项目待确认")
    lines.append(escape(massage_duty_date_text(snapshot)))
    lines.append(massage_tag_line())
    caption = "\n".join(lines)
    return caption[:1024]


def _photos_by_code(snapshot):
    grouped = {}
    for photo in snapshot["photos"]:
        grouped.setdefault(photo["code"], []).append(photo)
    return grouped


def _send_massage_blocks(bot, snapshot):
    message_ids = []
    grouped = _photos_by_code(snapshot)
    for code in massage_photo_codes(snapshot):
        caption = massage_photo_caption(snapshot, code)
        item = dict(grouped[code][0])
        item["code"] = code
        message_ids.append(_send_one_media(bot, snapshot, item, caption=caption))
        time.sleep(SEND_GAP_SECONDS)
    return message_ids


def _send_photos(bot, snapshot):
    grouped = _photos_by_code(snapshot)
    message_ids = []
    for code in snapshot["codes"]:
        for item in grouped.get(code) or []:
            message_ids.append(_send_one_media(bot, snapshot, item))
            time.sleep(SEND_GAP_SECONDS)
    return message_ids


def _send_one_media(bot, snapshot, item, caption=None):
    caption = caption or _media_caption(snapshot, item["code"])
    markup = photo_keyboard(snapshot, item["code"])
    sender = bot.send_video if item["media_type"] == "video" else bot.send_photo
    sent = _call(
        sender,
        HUB_CHANNEL_ID,
        item["file_id"],
        caption=caption,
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
        logger.exception("会所频道照片按钮补链失败 message_id=%s", sent.message_id)
    return sent.message_id


def venue_first_links():
    links = []
    for venue_id in hub_venue_ids():
        post = _load_post(venue_id)
        message_ids = (post or {}).get("message_ids") or []
        if not message_ids:
            continue
        links.append((venue_id, int(message_ids[0])))
    return links


def footer_text():
    return "选择会所，跳到该会所本班第一张照片。"


def footer_keyboard(links=None):
    markup = types.InlineKeyboardMarkup()
    row = []
    for venue_id, message_id in links if links is not None else venue_first_links():
        label = HUB_VENUE_BUTTONS.get(venue_id) or venue_name(venue_id)
        row.append(types.InlineKeyboardButton(label, url=venue_jump_url(message_id)))
        if len(row) == 2:
            markup.row(*row)
            row = []
    if row:
        markup.row(*row)
    return markup


def footer_hash(links):
    payload = {
        "layout": FOOTER_LAYOUT_VERSION,
        "links": [{"venue_id": venue_id, "message_id": message_id} for venue_id, message_id in links],
    }
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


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
    return []


def _refresh_footer_now(bot, force=False):
    links = venue_first_links()
    if not links:
        return clear_footer(bot)
    content_hash = footer_hash(links)
    with _publish_lock:
        previous = _load_post(FOOTER_VENUE_ID)
        if (
            not force
            and previous
            and previous.get("content_hash") == content_hash
            and previous.get("message_ids")
        ):
            return previous["message_ids"]
        sent = _call(
            bot.send_message,
            HUB_CHANNEL_ID,
            footer_text(),
            disable_web_page_preview=True,
            disable_notification=True,
            reply_markup=footer_keyboard(links),
        )
        first_shift = _load_post(links[0][0]) or {}
        shift_start = first_shift.get("shift_start") or current_shift_window()[0]
        shift_name = first_shift.get("shift_name") or current_shift_window()[2]
        _save_post(
            FOOTER_VENUE_ID,
            shift_start,
            shift_name,
            [sent.message_id],
            content_hash,
        )
        old_ids = (previous or {}).get("message_ids") or []
        leftover = _delete_ids(bot, old_ids) if old_ids else []
        if leftover:
            _save_post(
                FOOTER_VENUE_ID,
                shift_start,
                shift_name,
                leftover + [sent.message_id],
                content_hash,
            )
        logger.info("会所频道挂底已更新 venues=%s message_id=%s", len(links), sent.message_id)
        time.sleep(SEND_GAP_SECONDS)
        return [sent.message_id]


def refresh_footer(bot, force=False):
    try:
        return _refresh_footer_now(bot, force=force)
    except Exception:
        logger.exception("会所频道挂底刷新失败")
        return None


def clear_paused_venue(bot, venue_id):
    previous = _load_post(venue_id)
    if not previous:
        return []
    leftover = _delete_ids(bot, previous.get("message_ids") or [])
    if leftover:
        _save_post(
            venue_id,
            previous["shift_start"],
            previous["shift_name"],
            leftover,
            previous.get("content_hash"),
        )
        return leftover
    _delete_post(venue_id)
    return []


def publish_venue(bot, venue_id, now=None):
    if venue_id not in HUB_CANDIDATE_IDS:
        return None
    if venue_id not in hub_venue_ids():
        clear_paused_venue(bot, venue_id)
        refresh_footer(bot, force=True)
        return None
    snapshot = load_snapshot(venue_id, now=now)
    content_hash = snapshot_hash(snapshot)
    previous = _load_post(venue_id)
    if previous and previous.get("content_hash") == content_hash and previous.get("message_ids"):
        logger.info("会所频道出勤未变化 venue=%s", venue_id)
        refresh_footer(bot)
        return previous["message_ids"]

    new_ids = []
    with _publish_lock:
        try:
            if venue_id in PRICE_MEDIA_VENUE_IDS:
                new_ids.extend(_send_massage_blocks(bot, snapshot))
            else:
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
            logger.exception("会所频道出勤同步失败 venue=%s", venue_id)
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
        "会所频道出勤已同步 venue=%s codes=%s photos=%s messages=%s",
        venue_id,
        len(snapshot["codes"]),
        len(snapshot["photos"]),
        len(new_ids),
    )
    refresh_footer(bot, force=True)
    return new_ids


def schedule_venue(bot, venue_id, delay=QUIET_SECONDS):
    if venue_id not in HUB_CANDIDATE_IDS:
        return
    with _timers_lock:
        previous = _timers.pop(venue_id, None)
        if previous:
            previous.cancel()
        timer = threading.Timer(delay, _fire, args=(bot, venue_id))
        timer.daemon = True
        _timers[venue_id] = timer
        timer.start()


def schedule_all(bot, delay=STARTUP_DELAY_SECONDS):
    venue_ids = list(hub_venue_ids())
    paused = [venue_id for venue_id in HUB_CANDIDATE_IDS if venue_id not in venue_ids]
    for venue_id in paused:
        schedule_venue(bot, venue_id, delay=delay)
    for index, venue_id in enumerate(venue_ids):
        schedule_venue(bot, venue_id, delay=delay + (index + len(paused)) * 8)
    footer_delay = delay + (len(venue_ids) + len(paused)) * 8 + 20
    timer = threading.Timer(footer_delay, lambda: refresh_footer(bot, force=True))
    timer.daemon = True
    timer.start()


def _fire(bot, venue_id):
    with _timers_lock:
        _timers.pop(venue_id, None)
    try:
        publish_venue(bot, venue_id)
    except Exception:
        logger.exception("会所频道出勤定时同步失败 venue=%s", venue_id)
