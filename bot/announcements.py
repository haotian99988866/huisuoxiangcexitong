"""Public announcements indexed only from successfully published sync jobs."""
import json
import re
import os
import logging
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from db import get_conn
from channel_sync_clean import LINK, extract_map_urls, is_map_url


logger = logging.getLogger(__name__)
REGIONS = ("柬埔寨", "泰国", "越南", "老挝", "缅甸", "菲律宾", "马来西亚", "新加坡", "印度尼西亚", "文莱", "东帝汶")
REGION_TAG = re.compile(r"#(柬埔寨|泰国|越南|老挝|缅甸|菲律宾|马来西亚|新加坡|印度尼西亚|印尼|文莱|东帝汶)(?:新闻|资讯)?(?!\w)")


def retention_cutoff():
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=72)


def expire_news():
    from announcement_video import cache_key, video_cache

    cutoff = retention_cutoff()
    conn = get_conn()
    removed = 0
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE channel_announcements SET enabled=0 WHERE published_at<%s", (cutoff,))
            conn.commit()
            cur.execute("SELECT id,media FROM channel_announcements"
                        " WHERE published_at<%s AND (body<>'' OR JSON_LENGTH(media)>0)", (cutoff,))
            rows = cur.fetchall()
            for row in rows:
                media = json.loads(row["media"]) if isinstance(row["media"], str) else row["media"]
                try:
                    for item in media:
                        path = local_media_path(item["filename"])
                        if path.is_symlink():
                            raise ValueError("Refusing to delete linked announcement media")
                        if path.exists() and path.suffix == ".mp4":
                            cached = video_cache(path.parent).get(cache_key(path))
                            if cached is not None:
                                cached.unlink(missing_ok=True)
                        path.unlink(missing_ok=True)
                except (OSError, ValueError):
                    logger.exception("Cannot clean expired announcement %s; retrying next cycle", row["id"])
                    continue
                cur.execute("UPDATE channel_announcements SET body='',media='[]'"
                            " WHERE id=%s AND enabled=0 AND published_at<%s", (row["id"], cutoff))
                conn.commit()
                removed += 1
        if removed:
            logger.info("Removed content and local media for %s expired announcements", removed)
        return removed
    finally:
        conn.close()


def media_directory():
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Huisuo" / "announcement-media"


def local_media_path(filename):
    if not isinstance(filename, str) or not re.fullmatch(r"\d+-\d+\.(mp4|webm|jpg)", filename):
        raise ValueError("公告媒体文件名无效")
    return media_directory() / filename


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_announcements (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                job_key VARCHAR(255) NOT NULL UNIQUE,
                message_ids JSON NOT NULL,
                body MEDIUMTEXT NOT NULL,
                media JSON NOT NULL,
                published_at DATETIME NOT NULL,
                enabled TINYINT(1) NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_announcement_date (enabled,published_at,id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        conn.commit()
    finally:
        conn.close()


def save(job_key, message_ids, body, media, published_at, enabled=True):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO channel_announcements (job_key,message_ids,body,media,published_at,enabled)"
                " VALUES (%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE job_key=VALUES(job_key)",
                (job_key, json.dumps(message_ids), body, json.dumps(media),
                 published_at.replace(tzinfo=None), enabled),
            )
        conn.commit()
    finally:
        conn.close()


def indexed_keys():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT job_key FROM channel_announcements")
            return {row["job_key"] for row in cur.fetchall()}
    finally:
        conn.close()


def summary(body, media):
    text = re.sub(r"\s+", " ", body).strip()
    return text[:90] + ("…" if len(text) > 90 else "") if text else (
        "视频公告" if any(item["kind"] == "video" for item in media) else "图片公告"
    )


def map_coordinates(url):
    if not is_map_url(url):
        return None
    parsed = urlsplit(url)
    values = parse_qs(parsed.query)
    candidates = []
    if "mlat" in values and "mlon" in values:
        candidates.append(f"{values['mlat'][0]},{values['mlon'][0]}")
    for key in ("ll", "query", "q", "center", "destination", "daddr", "map"):
        candidates.extend(values.get(key, []))
    candidates.append(unquote(parsed.path))
    for value in candidates:
        match = re.search(r"(?<![\d.])(-?\d{1,2}(?:\.\d+)?)\s*[,;]\s*(-?\d{1,3}(?:\.\d+)?)(?![\d.])", value)
        if not match:
            match = re.search(r"@(-?\d{1,2}(?:\.\d+)?),(-?\d{1,3}(?:\.\d+)?)", value)
        if not match:
            match = re.search(r"!3d(-?\d{1,2}(?:\.\d+)?)!4d(-?\d{1,3}(?:\.\d+)?)", value)
        if match:
            latitude, longitude = float(match[1]), float(match[2])
            if -90 <= latitude <= 90 and -180 <= longitude <= 180:
                return latitude, longitude
    return None


def map_previews(body):
    previews = []
    for url in extract_map_urls(body):
        coordinates = map_coordinates(url)
        preview_url = None
        if coordinates:
            latitude, longitude = coordinates
            west, east = round(max(-180, longitude - 0.01), 6), round(min(180, longitude + 0.01), 6)
            south, north = round(max(-90, latitude - 0.01), 6), round(min(90, latitude + 0.01), 6)
            query = urlencode({
                "bbox": f"{west},{south},{east},{north}",
                "layer": "mapnik",
                "marker": f"{latitude},{longitude}",
            })
            preview_url = f"https://www.openstreetmap.org/export/embed.html?{query}"
        previews.append({"url": url, "preview_url": preview_url})
    return previews


def _without_map_urls(text):
    return LINK.sub(
        lambda match: "" if is_map_url(match.group(0)) else match.group(0),
        text or "",
    ).strip()


def reading_text(body, media):
    display_body = _without_map_urls(body)
    lines = display_body.splitlines()
    first = lines[0].strip() if lines else ""
    tag = re.match(r"^#([^\s:：]{1,20})[：:]\s*", first)
    category = tag[1] if tag else "频道资讯"
    headline = first[tag.end():].strip() if tag else first
    if not headline:
        headline = summary("", media) if media else "文字公告"
    complete_title = len(headline) <= 120
    title = headline if complete_title else headline[:120] + "…"
    content = "\n".join(lines[1:]).strip() if first and complete_title else display_body
    excerpt = re.sub(r"\s+", " ", content).strip()
    return {"title": title, "category": category, "content": content,
            "excerpt": excerpt[:100] + ("…" if len(excerpt) > 100 else "")}


def serialize(row, detail=False, *, media_base="/announcement-media"):
    media = json.loads(row["media"]) if isinstance(row["media"], str) else row["media"]
    reading = reading_text(row["body"], media)
    cover_index = next((index for index, item in enumerate(media)
                        if item["kind"] in {"photo", "video"}), None)
    result = {
        "id": row["id"], "summary": summary(row["body"], media),
        "title": reading["title"], "category": reading["category"], "excerpt": reading["excerpt"],
        "cover": {"kind": media[cover_index]["kind"],
                  "url": f"{media_base}/{row['id']}/{cover_index}"} if cover_index is not None else None,
        "has_video": any(item["kind"] == "video" for item in media),
        "maps": map_previews(row["body"]),
        "published_at": row["published_at"].isoformat(timespec="seconds") + "Z",
        "media_count": len(media),
    }
    if detail:
        result["body"] = row["body"]
        result["content"] = reading["content"]
        result["media"] = [
            {"kind": item["kind"], "url": f"{media_base}/{row['id']}/{index}"}
            for index, item in enumerate(media)
        ]
    return result


def tagged_regions(body):
    first = body.split("\n", 1)[0]
    return {"印度尼西亚" if match == "印尼" else match for match in REGION_TAG.findall(first)}


def catalog(page=1, *, region="all"):
    if type(page) is not int or not 1 <= page <= 100000:
        raise ValueError("请输入有效页码")
    if not isinstance(region, str) or region not in ("all", "unknown", *REGIONS):
        raise ValueError("请选择有效的资讯地区")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cutoff = retention_cutoff()
            if region != "all":
                total, offset, selected = 0, 0, []
                last = deque(maxlen=20)
                while True:
                    cur.execute("SELECT id,body FROM channel_announcements WHERE enabled=1 AND published_at>=%s"
                                " ORDER BY published_at DESC,id DESC LIMIT 200 OFFSET %s", (cutoff, offset))
                    rows = cur.fetchall()
                    for row in rows:
                        tags = tagged_regions(row["body"])
                        if region in tags or region == "unknown" and not tags:
                            if (page - 1) * 20 <= total < page * 20:
                                selected.append(row["id"])
                            last.append(row["id"])
                            total += 1
                    if len(rows) < 200:
                        break
                    offset += len(rows)
                pages = max(1, (total + 19) // 20)
                if page > pages:
                    page = pages
                    selected = list(last)[-(total % 20 or 20):] if total else []
                if not selected:
                    return {"items": [], "page": page, "pages": pages, "total": total}
                placeholders = ",".join(["%s"] * len(selected))
                cur.execute(f"SELECT * FROM channel_announcements WHERE enabled=1 AND published_at>=%s"
                            f" AND id IN ({placeholders}) ORDER BY published_at DESC,id DESC", (cutoff, *selected))
                return {"items": [serialize(row) for row in cur.fetchall()],
                        "page": page, "pages": pages, "total": total}
            cur.execute("SELECT COUNT(*) AS total FROM channel_announcements"
                        " WHERE enabled=1 AND published_at>=%s", (cutoff,))
            total = cur.fetchone()["total"]
            pages = max(1, (total + 19) // 20)
            page = min(page, pages)
            cur.execute(
                "SELECT * FROM channel_announcements WHERE enabled=1 AND published_at>=%s"
                " ORDER BY published_at DESC,id DESC LIMIT 20 OFFSET %s", (cutoff, (page - 1) * 20),
            )
            return {"items": [serialize(row) for row in cur.fetchall()],
                    "page": page, "pages": pages, "total": total}
    finally:
        conn.close()


def detail(ident):
    if type(ident) is not int or not 1 <= ident <= 9223372036854775807:
        raise ValueError("公告编号无效")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM channel_announcements WHERE id=%s AND enabled=1"
                        " AND published_at>=%s", (ident, retention_cutoff()))
            row = cur.fetchone()
            return serialize(row, detail=True) if row else None
    finally:
        conn.close()


def media_file(ident, index):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT media FROM channel_announcements WHERE id=%s AND enabled=1"
                        " AND published_at>=%s", (ident, retention_cutoff()))
            row = cur.fetchone()
            if not row:
                return None
            media = json.loads(row["media"]) if isinstance(row["media"], str) else row["media"]
            return media[index] if 0 <= index < len(media) else None
    finally:
        conn.close()
