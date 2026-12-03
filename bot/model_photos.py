"""Live-only model photo collections with local pictures and Telegram video links."""
import json
import re

from db import get_conn
from service_posts import local_media_path

SOURCE_ID = 4474230570
SOURCE_USERNAME = "jpmtTG"
PAGE_SIZE = 20


def image_path(filename):
    if not isinstance(filename, str) or not re.fullmatch(r"[1-9]\d*-(?:photo|thumb)\.jpg", filename):
        raise ValueError("写真图片编号无效")
    return local_media_path(f"{SOURCE_ID}-1.jpg").parent / "model-photos" / filename


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS model_photo_posts (
                message_id BIGINT PRIMARY KEY,
                title VARCHAR(255) NOT NULL,
                body MEDIUMTEXT NOT NULL,
                media JSON NOT NULL,
                photo_count INT NOT NULL,
                video_count INT NOT NULL,
                published_at DATETIME NOT NULL,
                INDEX model_photo_date (published_at,message_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        conn.commit()
    finally:
        conn.close()


def save(message_id, title, body, media, published_at):
    photos = sum(item["type"] == "photo" for item in media)
    videos = sum(item["type"] == "video" for item in media)
    if not media or photos + videos != len(media):
        raise ValueError("写真作品必须包含照片或视频")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO model_photo_posts
                (message_id,title,body,media,photo_count,video_count,published_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE message_id=VALUES(message_id)""",
                        (message_id, title, body, json.dumps(media), photos, videos, published_at))
        conn.commit()
    finally:
        conn.close()


def serialize(row, *, detail=False):
    media = json.loads(row["media"]) if isinstance(row["media"], str) else row["media"]
    ident = row["message_id"]
    cover_index = next((i for i, item in enumerate(media) if item["type"] == "photo"), None)
    if cover_index is None:
        cover_index = next((i for i, item in enumerate(media) if item.get("thumb")), None)
    result = {
        "id": ident, "title": row["title"],
        "cover": f"model-photos/{ident}/media/{cover_index}?thumb=1" if cover_index is not None else None,
        "photo_count": row["photo_count"], "video_count": row["video_count"],
        "published_at": row["published_at"].isoformat() + "Z",
    }
    if detail:
        result["body"] = row["body"]
        result["media"] = [{
            "type": item["type"],
            "url": (f"model-photos/{ident}/media/{index}" if item["type"] == "photo"
                    else f"https://t.me/{SOURCE_USERNAME}/{item['message_id']}"),
            "thumb": (f"model-photos/{ident}/media/{index}?thumb=1" if item.get("thumb") else None),
            "duration": item.get("duration"),
        } for index, item in enumerate(media)]
    return result


def catalog(page=1, kind="all", *, query=""):
    if type(page) is not int or not 1 <= page <= 10000:
        raise ValueError("页码不合法")
    if not isinstance(kind, str) or kind not in {"all", "photos", "videos"}:
        raise ValueError("写真分类不合法")
    if not isinstance(query, str) or len(query) > 50:
        raise ValueError("搜索关键词须为不超过50字的文字")
    query = query.strip()
    conditions, params = [], []
    if kind != "all":
        conditions.append("photo_count>0" if kind == "photos" else "video_count>0")
    if query:
        pattern = "%" + query.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        conditions.append("(title LIKE %s ESCAPE '!' OR body LIKE %s ESCAPE '!')")
        params.extend((pattern, pattern))
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS n FROM model_photo_posts {where}", params)
            total = cur.fetchone()["n"]
            cur.execute(f"SELECT * FROM model_photo_posts {where} "
                        "ORDER BY published_at DESC,message_id DESC LIMIT %s OFFSET %s",
                        [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE])
            rows = cur.fetchall()
        return {"items": [serialize(row) for row in rows], "page": page, "total": total,
                "has_more": page * PAGE_SIZE < total}
    finally:
        conn.close()


def detail(ident):
    if type(ident) is not int or not 1 <= ident <= 9223372036854775807:
        raise ValueError("作品编号无效")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM model_photo_posts WHERE message_id=%s", (ident,))
            row = cur.fetchone()
        return serialize(row, detail=True) if row else None
    finally:
        conn.close()


def media_path(ident, index, *, thumbnail=False):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT media FROM model_photo_posts WHERE message_id=%s", (ident,))
            row = cur.fetchone()
        if row is None:
            return None
        media = json.loads(row["media"]) if isinstance(row["media"], str) else row["media"]
        if not 0 <= index < len(media):
            return None
        item = media[index]
        filename = item.get("thumb") if thumbnail else item.get("file")
        return image_path(filename) if filename else None
    finally:
        conn.close()
