"""Independent catalog for vehicle and document check notices."""
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from announcements import local_media_path as announcement_media_path, serialize
from channel_sync_clean import LINK, clean_text, is_map_url
from db import get_conn
from service_posts import CONTACT_FIELD, EMAIL, PHONE


START_AT = datetime(2026, 12, 5, tzinfo=timezone(timedelta(hours=7))).astimezone(timezone.utc)
CHECK = re.compile(
    r"查车|查車|查护照|查護照|查证件|查證件|查房|检查|檢查|交警.{0,12}(?:执勤|執勤|检查|檢查|查)|"
    r"警察|宪兵|憲兵|警力|"
    r"(?:移民局|警察|警方|宪兵|憲兵).{0,12}"
    r"(?:检查|檢查|查证件|查證件|查护照|查護照|查楼|查樓|"
    r"突查|搜查|清查|封楼|封樓|封锁|封鎖|占领|占領)|"
    r"(?:移民局|警察|警方|宪兵|憲兵).{0,12}查(?!询|詢|找|看|明|阅|閱)"
    r".{0,16}(?:公司|商铺|商鋪|商舖|店铺|店鋪|店舖|商店)|"
    r"(?:公司|商铺|商鋪|商舖|店铺|店鋪|店舖|商店).{0,12}"
    r"(?:被|遭).{0,6}(?:移民局|警察|警方|宪兵|憲兵).{0,8}"
    r"查(?!询|詢|找|看|明|阅|閱)|"
    r"(?:有|来了|來了|很多|大量|多名).{0,6}"
    r"(?:移民局|警察|警方|宪兵|憲兵).{0,12}(?:注意|小心)",
    re.IGNORECASE,
)


def relevant(text):
    return bool(CHECK.search(unicodedata.normalize("NFKC", text or "")))


def clean_body(text, entities=()):
    text = clean_text(text, entities, additional_contacts=(EMAIL,))
    text = "".join(char for char in text if unicodedata.category(char) != "Cf")
    lines = []
    for line in text.splitlines():
        match = CONTACT_FIELD.search(line)
        if match:
            line = line[:match.start()].rstrip()

        def strip_phone(match):
            digits = re.sub(r"\D", "", match.group())
            if 7 <= len(digits) <= 15 and not re.fullmatch(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}", match.group()):
                return ""
            return match.group()

        parts = []
        cursor = 0
        for link in LINK.finditer(line):
            parts.append(PHONE.sub(strip_phone, line[cursor:link.start()]))
            parts.append(link.group() if is_map_url(link.group()) else PHONE.sub(strip_phone, link.group()))
            cursor = link.end()
        parts.append(PHONE.sub(strip_phone, line[cursor:]))
        line = "".join(parts)
        if line.strip():
            lines.append(line.strip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def local_media_path(filename):
    path = announcement_media_path(filename)
    return path.parent.parent / "check-alert-media" / path.name


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS check_alerts (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                job_key VARCHAR(255) NOT NULL UNIQUE,
                message_ids JSON NOT NULL,
                body MEDIUMTEXT NOT NULL,
                media JSON NOT NULL,
                published_at DATETIME NOT NULL,
                enabled TINYINT(1) NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX check_alert_date (enabled,published_at,id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        conn.commit()
    finally:
        conn.close()


def save(key, ids, body, media, published_at):
    if published_at.astimezone(timezone.utc) < START_AT:
        raise ValueError("消息早于授权收录时间")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO check_alerts (job_key,message_ids,body,media,published_at)
                VALUES (%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE job_key=VALUES(job_key)""",
                        (key, json.dumps(ids), body, json.dumps(media),
                         published_at.astimezone(timezone.utc).replace(tzinfo=None)))
        conn.commit()
    finally:
        conn.close()


def enable(key):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE check_alerts SET enabled=1 WHERE job_key=%s", (key,))
            cur.execute("SELECT enabled FROM check_alerts WHERE job_key=%s", (key,))
            row = cur.fetchone()
            if not row or not row["enabled"]:
                raise ValueError("已发布的提醒未找到，无法展示")
        conn.commit()
    finally:
        conn.close()


def indexed_body(key):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT body FROM check_alerts WHERE job_key=%s AND enabled=1", (key,))
            row = cur.fetchone()
            if not row:
                raise ValueError("已发布的提醒未找到，无法添加地图")
            return row["body"]
    finally:
        conn.close()


def serialize_alert(row, detail=False):
    result = serialize(row, detail=detail, media_base="/check-alert-media")
    result["category"] = "查车 / 查证件"
    return result


def catalog(page=1):
    if type(page) is not int or not 1 <= page <= 100000:
        raise ValueError("请输入有效页码")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS total FROM check_alerts WHERE enabled=1")
            total = cur.fetchone()["total"]
            pages = max(1, (total + 19) // 20)
            page = min(page, pages)
            cur.execute("""SELECT * FROM check_alerts WHERE enabled=1
                ORDER BY published_at DESC,id DESC LIMIT 20 OFFSET %s""", ((page - 1) * 20,))
            return {"items": [serialize_alert(row) for row in cur.fetchall()],
                    "page": page, "pages": pages, "total": total}
    finally:
        conn.close()


def detail(ident):
    if type(ident) is not int or not 1 <= ident <= 9223372036854775807:
        raise ValueError("消息编号无效")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM check_alerts WHERE id=%s AND enabled=1", (ident,))
            row = cur.fetchone()
            return serialize_alert(row, detail=True) if row else None
    finally:
        conn.close()


def media_file(ident, index):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT media FROM check_alerts WHERE id=%s AND enabled=1", (ident,))
            row = cur.fetchone()
            if row is None:
                return None
            media = json.loads(row["media"]) if isinstance(row["media"], str) else row["media"]
            return media[index] if 0 <= index < len(media) else None
    finally:
        conn.close()
