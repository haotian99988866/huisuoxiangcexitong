"""Persistent, once-per-post navigation for the owner's designated chats."""
import logging
import json
import threading
import time

import pymysql
from telebot import apihelper, types, util

from config.channels import LISTEN_CHANNELS
from db import get_conn
from link_registry import label as link_label, url as link_url
from mingxi_channel_album import MINGXI_CHANNEL_ID
from visit_stats import admin_ids
from welcome import VENUE_URL


logger = logging.getLogger(__name__)
CHANNEL_ID = -1002214279762
GROUP_ID = -1002165469154
NEWS_CHANNEL_ID = -1002402734271
ACTIVITY_CHANNEL_ID = -1002404607810
KH_CHANNEL_ID = -1002176473219
FEEDBACK_CHANNEL_ID = -1002371925352
MASSAGE_CHANNEL_ID = -1002324026180
VENUE_CHANNEL_ID = -1002181104032
DELIVERY_CHANNEL_ID = -1002239371429
WELFARE_CHANNEL_ID = -1003911112320
DELIVERY_SUBCHANNEL_IDS = frozenset((-1002219602447, -1002257887031, -1002433638615))
VENUE_SUBCHANNEL_IDS = frozenset(
    int(channel_id) for channel_id, config in LISTEN_CHANNELS.items()
    if config["venue_id"] in range(1, 7)
)
NO_AUTO_NAVIGATION_CHANNEL_IDS = frozenset(
    int(channel_id) for channel_id, config in LISTEN_CHANNELS.items()
    if config["venue_id"] in range(4, 10)
) | frozenset((
    ACTIVITY_CHANNEL_ID, KH_CHANNEL_ID, VENUE_CHANNEL_ID, DELIVERY_CHANNEL_ID,
    CHANNEL_ID, -1005904427825, -1005863266410,
))
CHANNEL_POST_CONTENT_TYPES = tuple(dict.fromkeys(("text", *util.content_type_media)))
VENUE_MENU_URL = "https://t.me/wnshs01/22455"
DELIVERY_MENU_URL = "https://t.me/qihaogg01/24437"
CHECK_ALERT_LABEL = "查车 / 查证件"
CHECK_ALERT_URL = "https://t.me/haotianxp999888666"
VENUE_MENU_TEXT = "🏨 会所导航\n选择下方入口直达频道"
DELIVERY_MENU_TEXT = "🛵 外送导航\n选择下方入口"
NEWS_LAYOUT = (
    (("delivery.menu", "", "success"), ("welfare", "", "primary"), ("venue.menu", "", "success")),
    (("nav.page", "", "primary"), ("bot.main", "", "success"), ("contact.haotian", "", "primary")),
)
VENUE_LAYOUT = (
    (("venue.mingxi.massage", "", "success"), ("venue.mingxi.pick", "", "success"),
     ("venue.mingxi.ktv", "", "success")),
    (("venue.dalang", "", "success"), ("venue.dihao", "", "success"), ("venue.wuxiang", "", "success")),
    (("news", "", "primary"), ("delivery.menu", "", "success"), ("welfare", "", "primary")),
    (("nav.page", "", "primary"), ("bot.main", "", "primary"), ("contact.haotian", "", "primary")),
)
DELIVERY_LAYOUT = (
    (("delivery.170", "🚘", "primary"), ("delivery.180", "🚘", "primary"),
     ("delivery.160", "🚘", "primary")),
    (("news", "", "primary"), ("venue.menu", "", "success"), ("welfare", "", "primary")),
    (("nav.page", "", "primary"), ("bot.main", "", "primary"), ("contact.haotian", "", "primary")),
)
CHANNEL_NAVIGATION_LAYOUT = (
    (("delivery.menu", "", "success"), ("welfare", "", "primary"), ("venue.menu", "", "success")),
    (("news", "", "primary"), ("nav.page", "", "primary")),
    (("bot.main", "", "primary"), ("contact.haotian", "", "primary")),
)
WELFARE_LAYOUT = (
    (("welfare.ai",), ("welfare.music",)),
    (("welfare.movies",),),
    (("welfare.jp",), ("welfare.us",), ("welfare.kr",)),
    (("welfare.cn",), ("welfare.cn.video",), ("welfare.cn.level3",)),
    (("welfare.model",), ("welfare.explore",), ("welfare.anchor",)),
    (("news",),),
    (("nav.home",),),
    (("contact.haotian",),),
)
MAIN_LAYOUT = (
    (("activity", "", "primary"), ("feedback", "", "primary")),
    (("delivery.menu", "", "success"), ("welfare", "", "primary"), ("venue.menu", "", "success")),
    (("news", "", "primary"),),
    (("bot.main", "", "primary"), ("contact.haotian", "", "primary")),
)
# Channel posts use the verified first-level menu; the group keeps MAIN_LAYOUT.
CHANNEL_LAYOUT = (
    (("feedback", "推荐服务", "primary"), ("info.jinbian", "", "primary")),
    (("delivery.home", "", "danger"), ("venue.home", "", "danger"),
     ("delivery.kh", "", "danger")),
    (("miniapp", "小程序", "success"), ("activity", "吉隆坡外送", "danger"),
     ("contact.haotian", "", "success")),
)
ACTIVITY_LAYOUT = (
    (("feedback", "推荐服务", "primary"), ("info.jinbian", "", "primary")),
    (("venue.home", "", "danger"), ("delivery.home", "西港外送", "danger"),
     ("delivery.kh", "", "danger")),
    (("miniapp", "小程序", "success"), ("nav.home", "返回导航", "primary"),
     ("contact.haotian", "", "success")),
)
KH_LAYOUT = (
    (("feedback", "推荐服务", "primary"), ("info.jinbian", "", "primary")),
    (("venue.home", "", "danger"), ("delivery.home", "西港外送", "danger"),
     ("activity", "吉隆坡外送", "danger")),
    (("miniapp", "小程序", "success"), ("nav.home", "返回导航", "primary"),
     ("contact.haotian", "", "success")),
)
VENUE_HUB_LAYOUT = (
    (("venue.dihao", "", "primary"), ("venue.wuxiang", "", "primary"),
     ("venue.dalang", "", "primary")),
    (("venue.mingxi.pick", "名玺会所", "primary"), ("venue.mingxi.massage", "", "primary"),
     ("venue.mingxi.ktv", "", "primary")),
    (("feedback", "推荐服务", "primary"), ("info.jinbian", "", "primary")),
    (("activity", "吉隆坡外送", "danger"), ("delivery.home", "西港外送", "danger"),
     ("delivery.kh", "", "danger")),
    (("miniapp", "小程序", "success"), ("nav.home", "返回导航", "primary"),
     ("contact.haotian", "", "success")),
)
# 西港外送／吉隆坡外送／金边外送／西港会所总频道及主导航频道已停用本频道自动挂按钮。
AUTO_NAVIGATION_CHANNEL_IDS = frozenset((
    FEEDBACK_CHANNEL_ID, WELFARE_CHANNEL_ID,
    *DELIVERY_SUBCHANNEL_IDS,
    *VENUE_SUBCHANNEL_IDS,
))
NAVIGATION_TEXT = "西港生活服务导航\n会所 · 外送 · 资讯 · 影音，选择下方入口"
ALBUM_QUIET_SECONDS = 20


def _resolved_row(layout_row):
    return tuple(
        (link_label(key), link_url(key), icon, style)
        for key, icon, style in layout_row
    )


def button_rows():
    return tuple(_resolved_row(row) for row in MAIN_LAYOUT)


def channel_button_rows():
    rows = []
    for layout_row in CHANNEL_LAYOUT:
        resolved = []
        for key, label, style in layout_row:
            text = label or link_label(key)
            url = VENUE_URL if key == "miniapp" else link_url(key)
            resolved.append((text, url, "", style))
        rows.append(tuple(resolved))
    return tuple(rows)


def _hub_style_rows(layout):
    rows = []
    for layout_row in layout:
        resolved = []
        for key, label, style in layout_row:
            text = label or link_label(key)
            url = VENUE_URL if key == "miniapp" else link_url(key)
            resolved.append((text, url, "", style))
        rows.append(tuple(resolved))
    return tuple(rows)


def venue_hub_button_rows():
    return _hub_style_rows(VENUE_HUB_LAYOUT)


def activity_button_rows():
    return _hub_style_rows(ACTIVITY_LAYOUT)


def kh_button_rows():
    return _hub_style_rows(KH_LAYOUT)


def news_button_rows():
    return tuple(_resolved_row(row) for row in NEWS_LAYOUT)


def venue_button_rows():
    return tuple(_resolved_row(row) for row in VENUE_LAYOUT)


def delivery_button_rows():
    return tuple(_resolved_row(row) for row in DELIVERY_LAYOUT)


def channel_navigation_button_rows():
    return tuple(_resolved_row(row) for row in CHANNEL_NAVIGATION_LAYOUT)


def welfare_button_rows():
    return tuple(
        tuple((link_label(key), link_url(key)) for (key,) in row)
        for row in WELFARE_LAYOUT
    )


def check_alert_row():
    return ((link_label("check"), link_url("check"), "", "primary"),)


def news_text():
    return " · ".join(link_label(key) for key in (
        "delivery.menu", "welfare", "venue.menu", "nav.page", "bot.main", "contact.haotian",
    ))


def _button(text, url, icon, style):
    label = f"{icon} {text}" if icon else text
    return types.InlineKeyboardButton(label, url=url, style=style)


def _keyboard(rows, row_width=2):
    markup = types.InlineKeyboardMarkup(row_width=row_width)
    for row in rows:
        markup.row(*(_button(text, url, icon, style) for text, url, icon, style in row))
    return markup


def add_check_button(markup):
    markup.row(_button(*check_alert_row()[0]))
    return markup


def keyboard(include_check=False):
    markup = _keyboard(button_rows(), row_width=3)
    return add_check_button(markup) if include_check else markup


def channel_keyboard():
    return _keyboard(channel_button_rows(), row_width=3)


def news_keyboard():
    markup = types.InlineKeyboardMarkup(row_width=3)
    for row in news_button_rows():
        markup.row(*(_button(text, url, icon, style) for text, url, icon, style in row))
    return add_check_button(markup)


def venue_keyboard():
    return _keyboard(venue_hub_button_rows(), row_width=3)


def activity_keyboard():
    return _keyboard(activity_button_rows(), row_width=3)


def kh_keyboard():
    return _keyboard(kh_button_rows(), row_width=3)


def venue_subchannel_keyboard():
    return add_check_button(_keyboard(venue_button_rows()[2:], row_width=3))


def delivery_keyboard():
    return add_check_button(_keyboard(delivery_button_rows()))


def delivery_subchannel_keyboard():
    return add_check_button(_keyboard(delivery_button_rows()[1:], row_width=3))


def channel_navigation_keyboard():
    return add_check_button(_keyboard(channel_navigation_button_rows(), row_width=3))


def welfare_keyboard():
    markup = types.InlineKeyboardMarkup(row_width=3)
    for row in welfare_button_rows():
        markup.row(*(types.InlineKeyboardButton(text, url=url) for text, url in row))
    return add_check_button(markup)


def __getattr__(name):
    if name == "BUTTON_ROWS":
        return button_rows()
    if name == "NEWS_BUTTON_ROWS":
        return news_button_rows()
    if name == "NEWS_BUTTONS":
        return tuple((text, url) for row in (*news_button_rows(), check_alert_row())
                     for text, url, _, _ in row)
    if name == "NEWS_TEXT":
        return news_text()
    if name == "CHECK_ALERT_ROW":
        return check_alert_row()
    if name == "VENUE_BUTTON_ROWS":
        return venue_button_rows()
    if name == "VENUE_SUBCHANNEL_BUTTON_ROWS":
        return venue_button_rows()[2:]
    if name == "DELIVERY_BUTTON_ROWS":
        return delivery_button_rows()
    if name == "CHANNEL_NAVIGATION_BUTTON_ROWS":
        return channel_navigation_button_rows()
    if name == "WELFARE_BUTTON_ROWS":
        return welfare_button_rows()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def auto_navigation_keyboard(chat_id):
    if chat_id == ACTIVITY_CHANNEL_ID:
        return activity_keyboard()
    if chat_id == KH_CHANNEL_ID:
        return kh_keyboard()
    if chat_id == FEEDBACK_CHANNEL_ID:
        return channel_navigation_keyboard()
    if chat_id == WELFARE_CHANNEL_ID:
        return welfare_keyboard()
    if chat_id == VENUE_CHANNEL_ID:
        return venue_keyboard()
    if chat_id in VENUE_SUBCHANNEL_IDS:
        return venue_subchannel_keyboard()
    if chat_id == DELIVERY_CHANNEL_ID:
        return delivery_keyboard()
    if chat_id in DELIVERY_SUBCHANNEL_IDS:
        return delivery_subchannel_keyboard()
    raise ValueError(f"No automatic navigation keyboard configured for chat {chat_id}")


def enqueue_recent_news():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id,message_ids,media,published_at>=("
                        "SELECT enabled_at FROM post_navigation_policy WHERE id=1) AS allow_companion"
                        " FROM channel_announcements WHERE enabled=1"
                        " AND published_at>=UTC_TIMESTAMP() - INTERVAL 72 HOUR ORDER BY id DESC")
            pending = []
            for row in cur.fetchall():
                ids = json.loads(row["message_ids"]) if isinstance(row["message_ids"], str) else row["message_ids"]
                if not ids or any(type(ident) is not int or ident <= 0 for ident in ids):
                    raise ValueError(f"Invalid news message IDs for announcement {row['id']}")
                media = json.loads(row["media"]) if isinstance(row["media"], str) else row["media"] or []
                button_ids = [ids[-1]] if media and len(ids) > len(media) else ids
                pending.append((NEWS_CHANNEL_ID, f"news:{row['id']}", min(button_ids), max(button_ids),
                                row["allow_companion"]))
            if pending:
                cur.executemany("INSERT INTO post_navigation_jobs"
                                " (chat_id,post_key,first_message_id,last_message_id,allow_companion,due_at)"
                                " VALUES (%s,%s,%s,%s,%s,UTC_TIMESTAMP())"
                                " ON DUPLICATE KEY UPDATE post_key=VALUES(post_key)", pending)
        conn.commit()
    finally:
        conn.close()


def accepts(message):
    if message.chat.id in NO_AUTO_NAVIGATION_CHANNEL_IDS:
        return False
    auto_navigation_channel = message.chat.id in AUTO_NAVIGATION_CHANNEL_IDS
    if not auto_navigation_channel and message.chat.id not in (CHANNEL_ID, GROUP_ID):
        return False
    if (message.content_type == "photo"
            and message.chat.id in (int(MINGXI_CHANNEL_ID), MASSAGE_CHANNEL_ID)):
        return False
    content_types = CHANNEL_POST_CONTENT_TYPES if auto_navigation_channel else ("text", "photo", "video")
    if message.content_type not in content_types:
        return False
    if not auto_navigation_channel and (
            getattr(message, "is_automatic_forward", False) or getattr(message, "via_bot", None)):
        return False
    author = getattr(message, "from_user", None)
    if author and author.is_bot:
        return False
    if (getattr(message, "text", None) or getattr(message, "caption", None)) == NAVIGATION_TEXT:
        return False
    if message.chat.id == GROUP_ID:
        return bool(author and author.id in admin_ids())
    return True


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS post_navigation_jobs (
                chat_id BIGINT NOT NULL,
                post_key VARCHAR(80) NOT NULL,
                first_message_id BIGINT NOT NULL,
                last_message_id BIGINT NOT NULL,
                due_at DATETIME NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'queued',
                result_id BIGINT NULL,
                error VARCHAR(255) NULL,
                PRIMARY KEY (chat_id,post_key),
                INDEX idx_post_navigation_pending (status,due_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("SHOW COLUMNS FROM post_navigation_jobs LIKE 'allow_companion'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE post_navigation_jobs ADD COLUMN allow_companion"
                            " TINYINT NOT NULL DEFAULT 0")
            cur.execute("SHOW COLUMNS FROM post_navigation_jobs LIKE 'album_captions'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE post_navigation_jobs ADD COLUMN album_captions JSON NULL")
            cur.execute("SHOW COLUMNS FROM post_navigation_jobs LIKE 'caption_changed'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE post_navigation_jobs ADD COLUMN caption_changed BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute("CREATE TABLE IF NOT EXISTS post_navigation_policy"
                        " (id INT PRIMARY KEY,enabled_at DATETIME NOT NULL)")
            cur.execute("INSERT IGNORE INTO post_navigation_policy VALUES (1,UTC_TIMESTAMP())")
        conn.commit()
    finally:
        conn.close()


def enqueue(message):
    album = getattr(message, "media_group_id", None)
    key = f"album:{album}" if album else f"message:{message.message_id}"
    delay = ALBUM_QUIET_SECONDS if album else 1
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO post_navigation_jobs"
                " (chat_id,post_key,first_message_id,last_message_id,due_at)"
                " VALUES (%s,%s,%s,%s,DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND))"
                " ON DUPLICATE KEY UPDATE"
                " due_at=IF(status='queued' AND VALUES(last_message_id)>last_message_id,"
                " VALUES(due_at),due_at),"
                " first_message_id=LEAST(first_message_id,VALUES(first_message_id)),"
                " last_message_id=GREATEST(last_message_id,VALUES(last_message_id))",
                (message.chat.id, key, message.message_id, message.message_id, delay),
            )
            if album and message.chat.id in (CHANNEL_ID, FEEDBACK_CHANNEL_ID):
                _capture_album_caption(cur, message, key)
        conn.commit()
    finally:
        conn.close()


def _capture_album_caption(cur, message, key):
    cur.execute("SELECT status,album_captions FROM post_navigation_jobs"
                " WHERE chat_id=%s AND post_key=%s FOR UPDATE", (message.chat.id, key))
    row = cur.fetchone()
    if not row:
        return
    caption = message.caption or ""
    if row["status"] == "sending":
        captions = json.loads(row["album_captions"]) if row["album_captions"] else {}
        previous = captions.get(str(message.message_id))
        entities = [entity.to_dict() for entity in (getattr(message, "caption_entities", None) or [])]
        changed = not previous or previous["text"] != caption or previous["entities"] != entities
        if (message.chat.id == FEEDBACK_CHANNEL_ID and changed) or (message.chat.id == CHANNEL_ID and caption):
            cur.execute("UPDATE post_navigation_jobs SET caption_changed=TRUE"
                        " WHERE chat_id=%s AND post_key=%s", (message.chat.id, key))
        return
    if row["status"] != "queued":
        return
    captions = json.loads(row["album_captions"]) if row["album_captions"] else {}
    version = getattr(message, "edit_date", None) or 0
    previous = captions.get(str(message.message_id))
    if previous and previous.get("version", 0) > version:
        return
    captions[str(message.message_id)] = {
        "text": caption,
        "entities": [entity.to_dict() for entity in (getattr(message, "caption_entities", None) or [])],
        "version": version,
    }
    cur.execute("UPDATE post_navigation_jobs SET album_captions=%s"
                " WHERE chat_id=%s AND post_key=%s",
                (json.dumps(captions, ensure_ascii=False), message.chat.id, key))


def _button_signature(button):
    if isinstance(button, dict):
        return (button.get("text"), button.get("url"))
    return (getattr(button, "text", None), getattr(button, "url", None))


def _markup_matches(actual, expected):
    if actual is None or expected is None:
        return False
    actual_rows = actual.to_dict().get("inline_keyboard") if hasattr(actual, "to_dict") else actual
    expected_rows = expected.to_dict()["inline_keyboard"]
    if len(actual_rows) != len(expected_rows):
        return False
    for actual_row, expected_row in zip(actual_rows, expected_rows):
        if len(actual_row) != len(expected_row):
            return False
        for actual_button, expected_button in zip(actual_row, expected_row):
            if _button_signature(actual_button) != (expected_button["text"], expected_button["url"]):
                return False
    return True


def _single_post_keyboard(chat_id):
    if chat_id == CHANNEL_ID:
        return channel_keyboard()
    if chat_id in AUTO_NAVIGATION_CHANNEL_IDS and chat_id not in NO_AUTO_NAVIGATION_CHANNEL_IDS:
        return auto_navigation_keyboard(chat_id)
    return None


def _requeue_single_message(message):
    key = f"message:{message.message_id}"
    delay = 1
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO post_navigation_jobs"
                " (chat_id,post_key,first_message_id,last_message_id,due_at,status)"
                " VALUES (%s,%s,%s,%s,DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND),'queued')"
                " ON DUPLICATE KEY UPDATE"
                " status=IF(status='sending','sending','queued'),"
                " error=IF(status='sending',error,NULL),"
                " due_at=IF(status='sending',due_at,"
                " DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND)),"
                " first_message_id=LEAST(first_message_id,VALUES(first_message_id)),"
                " last_message_id=GREATEST(last_message_id,VALUES(last_message_id))",
                (message.chat.id, key, message.message_id, message.message_id, delay, delay),
            )
        conn.commit()
    finally:
        conn.close()


def capture_album_edit(message):
    album = getattr(message, "media_group_id", None)
    if (message.chat.id not in (CHANNEL_ID, FEEDBACK_CHANNEL_ID) or not album
            or message.chat.id in NO_AUTO_NAVIGATION_CHANNEL_IDS):
        return
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            key = f"album:{album}"
            _capture_album_caption(cur, message, key)
            cur.execute("UPDATE post_navigation_jobs SET due_at=DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND)"
                        " WHERE chat_id=%s AND post_key=%s AND status='queued'",
                        (ALBUM_QUIET_SECONDS, message.chat.id, key))
        conn.commit()
    finally:
        conn.close()


def capture_post_edit(message):
    """Re-attach navigation after edits that drop or change single-post buttons."""
    if getattr(message, "media_group_id", None):
        capture_album_edit(message)
        return
    if message.chat.id == GROUP_ID or not accepts(message):
        return
    keyboard = _single_post_keyboard(message.chat.id)
    if keyboard is None:
        return
    if _markup_matches(getattr(message, "reply_markup", None), keyboard):
        return
    _requeue_single_message(message)


def _album_text(captions):
    parts = []
    entities = []
    offset = 0
    for message_id, item in sorted(captions.items(), key=lambda entry: int(entry[0])):
        text = item["text"]
        if not text:
            continue
        if parts:
            offset += 2
        parts.append(text)
        for entity in item["entities"]:
            entities.append(types.MessageEntity.de_json({**entity, "offset": entity["offset"] + offset}))
        offset += len(text.encode("utf-16-le")) // 2
    return "\n\n".join(parts), entities


def _album_unchanged(row):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT caption_changed FROM post_navigation_jobs"
                        " WHERE chat_id=%s AND post_key=%s", (row["chat_id"], row["post_key"]))
            current = cur.fetchone()
            return bool(current and not current["caption_changed"])
    finally:
        conn.close()


def claim():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM post_navigation_jobs WHERE status='queued'"
                        " AND due_at<=UTC_TIMESTAMP() ORDER BY due_at,chat_id,post_key LIMIT 1 FOR UPDATE")
            row = cur.fetchone()
            if row:
                cur.execute("UPDATE post_navigation_jobs SET status='sending'"
                            " WHERE chat_id=%s AND post_key=%s", (row["chat_id"], row["post_key"]))
        conn.commit()
        return row
    finally:
        conn.close()


def update(row, status, error=None, result_id=None, retry_seconds=0):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE post_navigation_jobs SET status=%s,error=%s,result_id=%s,"
                        " album_captions=IF(%s='sent',NULL,album_captions),"
                        " due_at=DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND)"
                        " WHERE chat_id=%s AND post_key=%s",
                        (status, error, result_id, status, retry_seconds, row["chat_id"], row["post_key"]))
        conn.commit()
    finally:
        conn.close()


def deliver(bot, row):
    if row["chat_id"] in NO_AUTO_NAVIGATION_CHANNEL_IDS:
        update(row, "skipped", "Automatic navigation disabled for this channel")
        return 1
    news = row["chat_id"] == NEWS_CHANNEL_ID
    companion = news and row["first_message_id"] != row["last_message_id"]
    auto_navigation_channel = row["chat_id"] in AUTO_NAVIGATION_CHANNEL_IDS
    message_id = row["first_message_id"]
    if auto_navigation_channel and row["post_key"].startswith("album:"):
        message_id = row["last_message_id"]
    if companion:
        update(row, "skipped", "Multi-message news cannot carry direct buttons; no companion posted")
        return 1
    if news:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM channel_announcements WHERE id=%s AND enabled=1"
                            " AND published_at>=UTC_TIMESTAMP() - INTERVAL 72 HOUR",
                            (int(row["post_key"].split(":")[1]),))
                visible = cur.fetchone()
        finally:
            conn.close()
        if not visible:
            update(row, "skipped", "News expired or unavailable")
            return 1
    if auto_navigation_channel:
        markup = auto_navigation_keyboard(row["chat_id"])
    else:
        if news:
            markup = news_keyboard()
        elif row["chat_id"] == CHANNEL_ID:
            markup = channel_keyboard()
        else:
            markup = keyboard()
    options = {}
    if row["chat_id"] == GROUP_ID or companion:
        options["reply_parameters"] = types.ReplyParameters(
            message_id=row["first_message_id"], allow_sending_without_reply=False)
    album = (row["chat_id"] in (CHANNEL_ID, FEEDBACK_CHANNEL_ID)
             and row["post_key"].startswith("album:"))
    captions = None
    text = news_text() if news else NAVIGATION_TEXT
    if album:
        if row.get("caption_changed"):
            update(row, "failed", "Album caption changed during previous attempt; inspect before publishing")
            logger.error("Album caption changed for %s", row["post_key"])
            return 1
        if not row.get("album_captions"):
            update(row, "failed", "Album captions unavailable; inspect before publishing")
            logger.error("Album captions unavailable for %s", row["post_key"])
            return 1
        captions = json.loads(row["album_captions"]) if isinstance(row["album_captions"], str) else row["album_captions"]
        caption_text, entities = _album_text(captions)
        if row["chat_id"] == FEEDBACK_CHANNEL_ID and not caption_text.strip():
            update(row, "skipped", "Album has no caption")
            return 1
        if caption_text:
            if len(caption_text.encode("utf-16-le")) // 2 > 4096:
                update(row, "failed", "Album captions exceed Telegram text limit")
                logger.error("Album captions exceed text limit for %s", row["post_key"])
                return 1
            text = caption_text
            options["entities"] = entities
    try:
        if ((auto_navigation_channel and not album)
                or (row["chat_id"] == CHANNEL_ID and row["post_key"].startswith("message:"))
                or (news and not companion)):
            sent = bot.edit_message_reply_markup(chat_id=row["chat_id"],
                                                 message_id=message_id,
                                                 reply_markup=markup, timeout=20)
        else:
            sent = bot.send_message(row["chat_id"], text, reply_markup=markup,
                                    disable_notification=True, disable_web_page_preview=True,
                                    timeout=20, **options)
    except apihelper.ApiTelegramException as error:
        if error.error_code == 400 and "message is not modified" in error.description.lower():
            update(row, "sent", result_id=message_id)
            logger.info("News navigation already present for %s", row["post_key"])
            return 1
        if error.error_code == 429:
            delay = max(1, int(error.result_json.get("parameters", {}).get("retry_after", 30)))
            update(row, "queued", "Telegram rate limit", retry_seconds=delay)
            logger.warning("Navigation rate limited in %s; waiting %s seconds", row["chat_id"], delay)
            return delay
        update(row, "failed" if error.error_code in (400, 403) else "uncertain",
               f"Telegram error {error.error_code}")
        logger.exception("Navigation rejected for %s:%s", row["chat_id"], row["post_key"])
    except Exception:
        update(row, "uncertain", "Send outcome unknown; inspect before retrying")
        logger.exception("Navigation send outcome unknown for %s:%s; not resent",
                         row["chat_id"], row["post_key"])
    else:
        result_id = sent.message_id if sent is not True else message_id
        if album and caption_text:
            update(row, "sending", result_id=result_id)
            try:
                removed = 0
                for message_id, item in sorted(captions.items(), key=lambda entry: int(entry[0])):
                    if not item["text"]:
                        continue
                    if removed:
                        time.sleep(5)
                    if not _album_unchanged(row):
                        raise RuntimeError("Album caption changed during publishing")
                    bot.edit_message_caption("", chat_id=row["chat_id"], message_id=int(message_id), timeout=20)
                    removed += 1
            except Exception:
                update(row, "uncertain", "Caption removal failed or changed; inspect original and navigation",
                       result_id=result_id)
                logger.exception("Album caption removal requires inspection for %s", row["post_key"])
                return 1
        update(row, "sent", result_id=result_id)
        logger.info("Navigation sent for %s:%s", row["chat_id"], row["post_key"])
    return 1


def worker(bot):
    next_news_scan = 0
    while True:
        delay = 1
        try:
            if time.monotonic() >= next_news_scan:
                enqueue_recent_news()
                next_news_scan = time.monotonic() + 30
            row = claim()
            if row:
                delay = deliver(bot, row)
        except pymysql.MySQLError:
            logger.exception("Navigation queue database unavailable; retrying in 5 seconds")
            delay = 5
        except ValueError:
            logger.exception("Invalid news navigation metadata; retrying in 30 seconds")
            delay = 30
        time.sleep(delay)


def start_worker(bot):
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE post_navigation_jobs SET status='uncertain',"
                        " error='Interrupted during send; inspect before retrying' WHERE status='sending'")
        conn.commit()
    finally:
        conn.close()
    threading.Thread(target=worker, args=(bot,), daemon=True, name="post-navigation").start()
    logger.warning("Post navigation READY: owner group posts and channel posts; albums grouped")
