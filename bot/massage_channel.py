"""Idempotent massage-channel staff posts, directory and daily attendance."""
from __future__ import annotations

from datetime import datetime
import html
import logging
import re
import threading
import time

import pymysql
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from db import get_conn
from duty_shift import current_shift_window
from link_registry import label as link_label, url as link_url
from post_navigation import venue_subchannel_keyboard
from price_catalog import format_price

logger = logging.getLogger(__name__)

CHANNEL_ID = "-1002324026180"
VENUE_ID = 1
DIRECTORY_MESSAGE_ID = 4939
SYNC_DELAY = 75
EDIT_INTERVAL = 5
_timers = {}
_timers_lock = threading.Lock()
_attendance_timers = {}
_attendance_timers_lock = threading.Lock()
_edit_lock = threading.Lock()
_attendance_lock = threading.Lock()
_last_edit_at = 0.0


def is_complete_message(text):
    return "【按摩出勤完整版】" in (text or "")


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS massage_channel_posts (
                    staff_id BIGINT NOT NULL PRIMARY KEY,
                    channel_id VARCHAR(32) NOT NULL,
                    code VARCHAR(16) NOT NULL,
                    msg_id BIGINT NOT NULL,
                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                        ON UPDATE CURRENT_TIMESTAMP,
                    UNIQUE KEY uq_massage_channel_code (channel_id, code),
                    KEY idx_massage_channel_msg (channel_id, msg_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS massage_channel_state (
                    channel_id VARCHAR(32) NOT NULL,
                    state_key VARCHAR(32) NOT NULL,
                    msg_id BIGINT NULL,
                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                        ON UPDATE CURRENT_TIMESTAMP,
                    PRIMARY KEY (channel_id, state_key)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )
            cur.execute("SHOW COLUMNS FROM attendance_daily LIKE 'attendance_origin'")
            if not cur.fetchone():
                cur.execute(
                    "ALTER TABLE attendance_daily ADD COLUMN attendance_origin "
                    "VARCHAR(16) NOT NULL DEFAULT 'text'"
                )
            cur.execute(
                """
                INSERT INTO massage_channel_state(channel_id,state_key,msg_id)
                VALUES(%s,'directory',%s)
                ON DUPLICATE KEY UPDATE channel_id=channel_id
                """,
                (CHANNEL_ID, DIRECTORY_MESSAGE_ID),
            )
        conn.commit()
    finally:
        conn.close()


def register_post(staff_id, code, msg_id, channel_id=CHANNEL_ID, *, preserve_existing=False):
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO massage_channel_posts(staff_id,channel_id,code,msg_id)
                VALUES(%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE
                    channel_id=VALUES(channel_id),code=VALUES(code),
                    msg_id=IF(%s,msg_id,VALUES(msg_id))
                """,
                (int(staff_id), str(channel_id), str(code), int(msg_id), preserve_existing),
            )
            cur.execute(
                "SELECT msg_id FROM massage_channel_posts "
                "WHERE staff_id=%s AND channel_id=%s AND code=%s",
                (int(staff_id), str(channel_id), str(code)),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("按摩档案工号与人员关联冲突，请人工核对")
        conn.commit()
        return int(row["msg_id"])
    except (pymysql.MySQLError, ValueError):
        conn.rollback()
        raise
    finally:
        conn.close()


def seed_existing_posts(rows, channel_id=CHANNEL_ID):
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for code, msg_id in rows:
                cur.execute(
                    """
                    SELECT id FROM staff_members
                    WHERE venue_id=%s AND code=%s
                      AND ended_at IS NULL AND deleted_at IS NULL
                    ORDER BY last_seen DESC,id DESC LIMIT 1
                    """,
                    (VENUE_ID, str(code)),
                )
                member = cur.fetchone()
                if member:
                    cur.execute(
                        """
                        INSERT IGNORE INTO massage_channel_posts
                            (staff_id,channel_id,code,msg_id)
                        VALUES(%s,%s,%s,%s)
                        """,
                        (member["id"], str(channel_id), str(code), int(msg_id)),
                    )
        conn.commit()
    finally:
        conn.close()


def _state_message_id(key):
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT msg_id FROM massage_channel_state "
                "WHERE channel_id=%s AND state_key=%s",
                (CHANNEL_ID, key),
            )
            row = cur.fetchone()
            return int(row["msg_id"]) if row and row["msg_id"] else None
    finally:
        conn.close()


def _set_state_message_id(key, msg_id):
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO massage_channel_state(channel_id,state_key,msg_id)
                VALUES(%s,%s,%s)
                ON DUPLICATE KEY UPDATE msg_id=VALUES(msg_id)
                """,
                (CHANNEL_ID, key, int(msg_id)),
            )
        conn.commit()
    finally:
        conn.close()


def _begin_attendance_send(old_id):
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO massage_channel_state(channel_id,state_key,msg_id)
                VALUES(%s,%s,%s)
                ON DUPLICATE KEY UPDATE msg_id=VALUES(msg_id)
                """,
                [(CHANNEL_ID, "attendance_previous", old_id or 0),
                 (CHANNEL_ID, "attendance", -1)],
            )
        conn.commit()
    except pymysql.MySQLError:
        conn.rollback()
        raise
    finally:
        conn.close()


def _delete_previous_attendance(bot):
    previous_id = _state_message_id("attendance_previous")
    if not previous_id:
        return
    try:
        _wait_for_edit_slot()
        if bot.delete_message(int(CHANNEL_ID), previous_id, timeout=20) is not True:
            raise RuntimeError("未确认删除旧按摩出勤消息")
    except telebot.apihelper.ApiTelegramException as exc:
        if exc.error_code != 400 or "message to delete not found" not in str(exc.description).lower():
            raise
    _set_state_message_id("attendance_previous", 0)


def record_photo_attendance_code(code, published_at):
    code = str(code or "").strip()
    if not re.fullmatch(r"\d{2,3}", code):
        raise ValueError(
            "Massage attendance photo code must be a 2-3 digit staff code"
        )

    shift_start, shift_end, shift = current_shift_window(published_at)
    conn = get_conn()
    locked = False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s,15) AS acquired", ("massage_photo_attendance",))
            locked = bool(cur.fetchone()["acquired"])
            if not locked:
                raise RuntimeError("Massage photo attendance lock unavailable")
            cur.execute(
                """
                SELECT id,duty_date,duty_shift,technician_codes,attendance_origin
                FROM attendance_daily
                WHERE venue_id=%s AND created_at >= %s AND created_at < %s
                ORDER BY created_at DESC,id DESC
                LIMIT 1 FOR UPDATE
                """,
                (VENUE_ID, shift_start, shift_end),
            )
            attendance = cur.fetchone()
            if attendance:
                codes = [
                    item.strip()
                    for item in (attendance["technician_codes"] or "").split(",")
                    if item.strip()
                ]
                if code not in codes:
                    codes.append(code)
                    cur.execute(
                        """
                        UPDATE attendance_daily
                        SET technician_codes=%s,
                            created_at=GREATEST(created_at,%s)
                        WHERE id=%s
                        """,
                        (
                            ",".join(codes),
                            published_at,
                            attendance["id"],
                        ),
                    )
                duty_date = attendance["duty_date"]
                duty_shift = attendance["duty_shift"]
            else:
                duty_date = shift_start.date()
                duty_shift = shift
                cur.execute(
                    """
                    DELETE st
                    FROM service_item_technicians st
                    JOIN service_items si ON si.id=st.service_item_id
                    WHERE si.venue_id=%s AND st.duty_date=%s
                    """,
                    (VENUE_ID, duty_date),
                )
                cur.execute(
                    """
                    INSERT INTO attendance_daily
                        (venue_id,duty_date,duty_shift,technician_codes,created_at,attendance_origin)
                    VALUES (%s,%s,%s,%s,%s,'photo')
                    ON DUPLICATE KEY UPDATE
                        technician_codes=IF(
                            FIND_IN_SET(%s,technician_codes)>0,
                            technician_codes,
                            CONCAT_WS(',',NULLIF(technician_codes,''),%s)
                        ),
                        created_at=GREATEST(created_at,VALUES(created_at))
                    """,
                    (
                        VENUE_ID,
                        duty_date,
                        duty_shift,
                        code,
                        published_at,
                        code,
                        code,
                    ),
                )
            cur.execute(
                """
                INSERT IGNORE INTO service_item_technicians
                    (service_item_id,duty_date,technician_code)
                SELECT si.id,%s,m.code
                FROM staff_slots slot
                JOIN staff_members m ON m.id=slot.staff_id
                JOIN service_items si ON si.venue_id=m.venue_id
                WHERE slot.venue_id=%s AND slot.code=%s
                  AND m.venue_id=%s AND m.code=slot.code
                  AND m.active_from<=%s AND m.ended_at IS NULL
                  AND m.deleted_at IS NULL AND m.blocked=0
                  AND JSON_CONTAINS(m.price_tags_json,
                                    JSON_QUOTE(CONCAT('service:',si.category)))
                """,
                (duty_date, VENUE_ID, code, VENUE_ID, published_at),
            )
        conn.commit()
        return {
            "duty_date": duty_date,
            "duty_shift": duty_shift,
            "codes": codes if attendance else [code],
        }
    except (pymysql.MySQLError, RuntimeError):
        conn.rollback()
        raise
    finally:
        if locked:
            with conn.cursor() as cur:
                cur.execute("SELECT RELEASE_LOCK(%s)", ("massage_photo_attendance",))
        conn.close()


def _retry_after(error):
    matched = re.search(r"retry after (\d+)", str(error), re.I)
    return int(matched.group(1)) if matched else None


def _wait_for_edit_slot():
    global _last_edit_at
    with _edit_lock:
        now = time.monotonic()
        wait = max(0.0, _last_edit_at + EDIT_INTERVAL - now)
        if wait:
            time.sleep(wait)
        _last_edit_at = time.monotonic()


def _edit_text(bot, msg_id, text, markup):
    while True:
        try:
            _wait_for_edit_slot()
            return bot.edit_message_text(
                text,
                int(CHANNEL_ID),
                int(msg_id),
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=markup,
            )
        except telebot.apihelper.ApiTelegramException as exc:
            wait = _retry_after(exc)
            if wait is None:
                raise
            logger.warning("Massage channel edit throttled; waiting %ss", wait)
            time.sleep(wait + 1)


def _edit_caption(bot, msg_id, caption, markup):
    while True:
        try:
            _wait_for_edit_slot()
            return bot.edit_message_caption(
                caption,
                int(CHANNEL_ID),
                int(msg_id),
                reply_markup=markup,
            )
        except telebot.apihelper.ApiTelegramException as exc:
            if exc.error_code == 400 and "message is not modified" in str(exc.description).lower():
                logger.debug("Massage archive caption already current msg=%s", msg_id)
                return
            wait = _retry_after(exc)
            if wait is None:
                raise
            logger.warning("Massage caption edit throttled; waiting %ss", wait)
            time.sleep(wait + 1)


def _staff_services(staff_id, duty_date=None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            if duty_date is None:
                cur.execute(
                    """
                    SELECT m.code,si.category,si.category_name,si.name,
                           si.price,si.duration
                    FROM staff_members m
                    LEFT JOIN service_items si ON si.venue_id=m.venue_id
                      AND JSON_CONTAINS(m.price_tags_json,
                                        JSON_QUOTE(CONCAT('service:',si.category)))
                    WHERE m.id=%s AND m.venue_id=%s
                    ORDER BY si.sort_order,si.id
                    """,
                    (staff_id, VENUE_ID),
                )
                return cur.fetchall()
            cur.execute(
                """
                SELECT m.code,si.category,si.category_name,si.name,
                       si.price,si.duration
                FROM staff_members m
                LEFT JOIN service_item_technicians st
                  ON st.technician_code=m.code
                 AND st.duty_date=%s
                LEFT JOIN service_items si ON si.id=st.service_item_id
                 AND si.venue_id=1
                WHERE m.id=%s AND m.venue_id=1
                ORDER BY si.sort_order,si.id
                """,
                (duty_date, staff_id),
            )
            rows = cur.fetchall()
            return rows
    finally:
        conn.close()


def staff_caption(staff_id, code, duty_date=None):
    rows = _staff_services(staff_id, duty_date)
    services = [
        row for row in rows
        if row.get("name")
    ]
    lines = ["名玺水汇按摩 · 技师资料", "", f"工号：{html.escape(str(code))}"]
    if services:
        lines.extend(["", "可服务项目："])
        for service in services:
            lines.extend([
                html.escape(service["name"]),
                f"价格：{format_price(service['price'])}美元｜"
                f"时长：{html.escape(service['duration'])}",
                "",
            ])
    else:
        lines.extend(["", "可服务项目待当班初稿确认"])
    lines.append("点击下方按钮进入完整档案")
    return "\n".join(lines).strip()


def _staff_markup(staff_id, code):
    from post_navigation import add_check_button

    markup = InlineKeyboardMarkup(row_width=2)
    markup.row(
        InlineKeyboardButton(
            f"查看{code}详细档案",
            url=f"https://t.me/haotianzhaopian_bot?startapp=staff_1_{staff_id}",
        ),
        InlineKeyboardButton(link_label("nav.home"), url=link_url("nav.home")),
    )
    markup.row(
        InlineKeyboardButton(link_label("bot.main"), url=link_url("bot.main")),
        InlineKeyboardButton(link_label("contact.haotian"), url=link_url("contact.haotian")),
    )
    return add_check_button(markup)


def sync_staff_post(bot, staff_id, code, msg_id):
    archive_msg_id = register_post(staff_id, code, msg_id, preserve_existing=True)
    _edit_caption(
        bot,
        archive_msg_id,
        staff_caption(staff_id, code),
        _staff_markup(staff_id, code),
    )
    schedule_directory_refresh(bot)


def sync_missing_staff_posts(bot, published_at):
    shift_start, shift_end, _ = current_shift_window(published_at)
    if shift_start != current_shift_window()[0]:
        return 0
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT photo.technician_code,photo.file_id,photo.channel_id,photo.msg_id,
                       photo.image_hash,photo.created_at
                FROM technician_photos photo
                WHERE photo.venue_id=%s AND photo.channel_id=%s
                  AND photo.created_at >= %s AND photo.created_at < %s
                  AND photo.status='matched' AND photo.technician_code IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM staff_slots slot
                      JOIN massage_channel_posts post ON post.staff_id=slot.staff_id
                                                     AND post.channel_id=photo.channel_id
                      WHERE slot.venue_id=photo.venue_id AND slot.code=photo.technician_code
                  )
                ORDER BY photo.created_at,photo.id
                """,
                (VENUE_ID, CHANNEL_ID, shift_start, shift_end),
            )
            photos = cur.fetchall()
    finally:
        conn.close()
    from staff_archive import archive_massage_attendance_photo

    created = 0
    for photo in photos:
        archived = archive_massage_attendance_photo(
            photo["technician_code"], photo["file_id"], photo["channel_id"],
            photo["msg_id"], photo["created_at"], image_hash=photo["image_hash"],
        )
        if archived["created_post"]:
            sync_staff_post(bot, archived["staff_id"], photo["technician_code"], photo["msg_id"])
            created += 1
    return created


def _directory_data():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.staff_id,p.code,p.msg_id,si.category,
                       si.category_name,si.name
                FROM massage_channel_posts p
                JOIN staff_members m ON m.id=p.staff_id
                LEFT JOIN service_items si ON si.venue_id=m.venue_id
                  AND JSON_CONTAINS(m.price_tags_json,
                                    JSON_QUOTE(CONCAT('service:',si.category)))
                WHERE p.channel_id=%s AND m.venue_id=1 AND m.ended_at IS NULL
                  AND m.deleted_at IS NULL AND m.blocked=0
                ORDER BY
                    FIELD(si.category,'small','medium','high','tcm','pedicure'),
                    si.sort_order,si.id,LENGTH(p.code),CAST(p.code AS UNSIGNED),p.code
                """,
                (CHANNEL_ID,),
            )
            return cur.fetchall()
    finally:
        conn.close()


def directory_text():
    groups = {}
    services = {}
    for row in _directory_data():
        key = row["category"] or "unclassified"
        groups.setdefault(key, {})
        groups[key][row["code"]] = row
        if row["name"]:
            services.setdefault(key, [])
            if row["name"] not in services[key]:
                services[key].append(row["name"])
    labels = {
        "small": "⭐️ 小项",
        "medium": "⭐️ 中项",
        "high": "⭐️ 高项",
        "tcm": "🧘 中医按摩",
        "pedicure": "🌸 修脚师",
        "unclassified": "待分项",
    }
    lines = [
        "名玺水汇按摩 · 技师档案目录",
        "",
        "点击工号，直接查看本频道对应技师资料。",
    ]
    for key in (*("small", "medium", "high", "tcm", "pedicure"), "unclassified"):
        people = list(groups.get(key, {}).values())
        if not people:
            continue
        lines += ["", f"<b>{labels[key]}</b>"]
        if services.get(key):
            lines.append("包含：" + "、".join(services[key]))
        for offset in range(0, len(people), 8):
            lines.append("  ·  ".join(
                f'<a href="https://t.me/c/2324026180/{int(item["msg_id"])}?single">'
                f'{html.escape(str(item["code"]))}</a>'
                for item in people[offset:offset + 8]
            ))
    lines += [
        "",
        "照片/视频由频道媒体消息维护；服务项目以人员档案和当前价目为准。",
        "实际出勤以当班正式公告为准。",
    ]
    return "\n".join(lines)


def _directory_markup():
    return venue_subchannel_keyboard()


def _post_message_ids(codes):
    normalized = [str(code) for code in codes]
    if not normalized:
        return {}
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT code,msg_id
                FROM massage_channel_posts
                WHERE channel_id=%s AND code IN ({",".join(["%s"] * len(normalized))})
                """,
                (CHANNEL_ID, *normalized),
            )
            return {
                str(row["code"]): int(row["msg_id"])
                for row in cur.fetchall()
            }
    finally:
        conn.close()


def _attendance_code_links(codes, post_message_ids):
    return "  ".join(
        (
            f'<a href="https://t.me/c/2324026180/{post_message_ids[code]}?single">'
            f"{html.escape(code)}</a>"
            if code in post_message_ids
            else html.escape(code)
        )
        for code in codes
    )


def _matched_photo_codes(cur, shift_start, shift_end):
    cur.execute(
        """
        SELECT DISTINCT technician_code
        FROM technician_photos
        WHERE venue_id=%s AND status='matched'
              AND technician_code IS NOT NULL
              AND created_at >= %s AND created_at < %s
        """,
        (VENUE_ID, shift_start, shift_end),
    )
    return {
        str(row["technician_code"]).strip()
        for row in cur.fetchall()
        if row.get("technician_code")
    }


def _load_attendance_for_shift(shift_start, shift_end, shift):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT duty_date,duty_shift,technician_codes
                FROM attendance_daily
                WHERE venue_id=%s AND created_at >= %s AND created_at < %s
                ORDER BY created_at DESC,id DESC
                LIMIT 1
                """,
                (VENUE_ID, shift_start, shift_end),
            )
            row = cur.fetchone()
            codes = {
                item.strip()
                for item in (row["technician_codes"] or "").split(",")
                if item.strip()
            } if row else set()
            duty_date = row["duty_date"] if row else shift_start.date()
            codes.update(_matched_photo_codes(cur, shift_start, shift_end))
            if not codes:
                return None
            return {
                "duty_date": duty_date,
                "duty_shift": row["duty_shift"] if row else shift,
                "codes": sorted(codes),
            }
    finally:
        conn.close()


def refresh_directory(bot):
    msg_id = _state_message_id("directory")
    text = directory_text()
    if len(text) > 4096:
        raise ValueError("Massage directory exceeds Telegram text limit")
    if not msg_id:
        raise RuntimeError("按摩技师档案目录编号缺失，请人工核实")
    try:
        _edit_text(bot, msg_id, text, _directory_markup())
    except telebot.apihelper.ApiTelegramException as exc:
        if exc.error_code != 400 or "message is not modified" not in str(exc.description).lower():
            raise
    return msg_id


def _fire_directory_refresh(bot):
    try:
        refresh_directory(bot)
    except Exception:
        logger.exception("Massage directory refresh failed")


def schedule_directory_refresh(bot):
    with _timers_lock:
        old = _timers.pop(CHANNEL_ID, None)
        if old:
            old.cancel()
        timer = threading.Timer(
            SYNC_DELAY, _fire_directory_refresh, args=(bot,)
        )
        timer.daemon = True
        _timers[CHANNEL_ID] = timer
        timer.start()


def publish_attendance(bot, attendance, source_message):
    duty_date = attendance["duty_date"]
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT si.category,si.category_name,si.name,si.price,si.duration,
                       GROUP_CONCAT(DISTINCT st.technician_code ORDER BY st.technician_code) AS codes
                FROM service_items si
                LEFT JOIN service_item_technicians st
                  ON st.service_item_id=si.id AND st.duty_date=%s
                WHERE si.venue_id=1
                GROUP BY si.id
                ORDER BY si.sort_order,si.id
                """,
                (duty_date,),
            )
            services = cur.fetchall()
            photo_codes = set()
            if source_message and getattr(source_message, "date", None):
                shift_start, shift_end, _ = current_shift_window(
                    datetime.fromtimestamp(source_message.date)
                )
                photo_codes = _matched_photo_codes(cur, shift_start, shift_end)
    finally:
        conn.close()
    shift = attendance["duty_shift"]
    shift = "白班" if shift == "早班" else shift
    lines = [
        "【按摩出勤完整版】",
        f"名玺水汇按摩 · {duty_date} · {shift}",
        "",
    ]
    categories = {}
    for service in services:
        categories.setdefault(
            (service["category"], service["category_name"]), []
        ).append(service)
    attendance_codes = {
        str(code).strip()
        for code in attendance.get("codes") or []
        if str(code).strip()
    }
    attendance_codes.update(photo_codes)
    categorized_codes = set()
    for items in categories.values():
        for item in items:
            categorized_codes.update(
                code.strip()
                for code in (item["codes"] or "").split(",")
                if code.strip()
            )
    attendance_codes.update(categorized_codes)
    attendance_codes = sorted(attendance_codes)
    post_message_ids = _post_message_ids(attendance_codes)
    for (_, category_name), items in categories.items():
        codes = sorted({
            code
            for item in items
            for code in (item["codes"] or "").split(",")
            if code
        })
        categorized_codes.update(codes)
        lines.append(f"<b>{html.escape(category_name)}</b>")
        for item in items:
            lines.append(
                f"项目：{html.escape(item['name'])}｜"
                f"{format_price(item['price'])}美元｜"
                f"{html.escape(item['duration'])}"
            )
        lines.extend([
            "工号：" + (
                _attendance_code_links(codes, post_message_ids)
                if codes else "—"
            ),
            "",
        ])
    unassigned_codes = sorted(set(attendance_codes) - categorized_codes)
    if unassigned_codes:
        lines.extend([
            "<b>待分项</b>",
            "工号：" + _attendance_code_links(unassigned_codes, post_message_ids),
            "",
        ])
    lines += [
        "仅表示本班出勤草稿或已确认图片工号，不代表实时在岗。",
        "照片/视频技师资料已收录到频道技师档案目录。",
    ]
    text = "\n".join(lines).strip()
    with _attendance_lock:
        old_id = _state_message_id("attendance")
        if old_id == -1:
            raise RuntimeError("按摩出勤完整版发送结果未确认，请核对频道并修复消息编号后再发布")
        _delete_previous_attendance(bot)
        _begin_attendance_send(old_id)
        _wait_for_edit_slot()
        sent = bot.send_message(
            int(CHANNEL_ID),
            text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=_directory_markup(),
            disable_notification=True,
        )
        sent_id = sent.message_id
        _set_state_message_id("attendance", sent_id)
        _delete_previous_attendance(bot)
        if source_message:
            bot.delete_message(
                source_message.chat.id,
                source_message.message_id,
                timeout=20,
            )
    schedule_directory_refresh(bot)
    return sent_id


def _fire_photo_attendance_refresh(
    bot, key, token, shift_start, shift_end, shift, after_message_id
):
    with _attendance_timers_lock:
        current = _attendance_timers.get(key)
        if current is None or current[0] is not token:
            return
        del _attendance_timers[key]
    try:
        if after_message_id:
            attendance_id = _state_message_id("attendance")
            if attendance_id and attendance_id > after_message_id:
                return
        attendance = _load_attendance_for_shift(shift_start, shift_end, shift)
        if attendance:
            publish_attendance(bot, attendance, None)
    except Exception:
        logger.exception("按摩出勤图片触发的名单刷新失败 shift=%s", shift_start)


def schedule_photo_attendance_refresh(bot, published_at, *, after_message_id=None):
    shift_start, shift_end, shift = current_shift_window(published_at)
    key = f"{CHANNEL_ID}:{shift_start.isoformat()}"
    token = object()
    timer = threading.Timer(
        SYNC_DELAY,
        _fire_photo_attendance_refresh,
        args=(bot, key, token, shift_start, shift_end, shift, after_message_id),
    )
    timer.daemon = True
    with _attendance_timers_lock:
        previous = _attendance_timers.pop(key, None)
        if previous:
            previous[1].cancel()
        _attendance_timers[key] = (token, timer)
    timer.start()


def seed_current_posts():
    codes = [
        "029", "002", "005", "008", "009", "010", "011", "013", "015",
        "016", "021", "022", "026", "028", "033", "060", "066", "068",
        "070", "090", "098", "099", "107", "109", "111", "112", "113",
        "115", "116", "117", "121",
    ]
    seed_existing_posts(
        [(code, msg_id) for code, msg_id in zip(codes, range(4908, 4939))]
    )
