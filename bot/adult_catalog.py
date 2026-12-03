"""Metadata and cover storage for the separate adult video directory."""
from db import get_conn
from service_posts import local_media_path

CHANNEL_ID = 4345293784
CHANNEL_USERNAME = "rhgqTg"
SOURCES = {
    4345293784: ("日本高清AV", "rhgqTg"),
    3850586724: ("欧美高清AV", "omgqTg"),
    3838356684: ("韩国三级", "hgsjtg"),
    4314063033: ("国产AV", "gcceTg"),
    2658880747: ("国产视频", "haotianyl299988866"),
    4348598329: ("国产三级片", "gcsjht"),
    4474230570: ("模特私拍", "jpmtTG"),
    4275947981: ("会所探花", "gcthTg"),
    4358728930: ("网红主播大秀", "dydsjdm"),
}
CATALOG_SOURCES = {source: value for source, value in SOURCES.items() if source != 4474230570}


def cover_path(message_id, source_id=CHANNEL_ID):
    if type(message_id) is not int or message_id < 1:
        raise ValueError("封面编号不合法")
    if type(source_id) is not int or source_id not in SOURCES:
        raise ValueError("来源频道不合法")
    filename = f"{message_id}.jpg" if source_id == CHANNEL_ID else f"{source_id}-{message_id}.jpg"
    return local_media_path(f"{source_id}-{message_id}.jpg").parent / "adult" / filename


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS adult_video_catalog (
                message_id BIGINT PRIMARY KEY,
                title VARCHAR(255) NOT NULL,
                duration INT NULL,
                has_cover TINYINT(1) NOT NULL DEFAULT 0,
                published_at DATETIME NOT NULL,
                INDEX adult_published (published_at, message_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS adult_video_catalog_v2 (
                source_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                title VARCHAR(255) NOT NULL,
                duration INT NULL,
                has_cover TINYINT(1) NOT NULL DEFAULT 0,
                published_at DATETIME NOT NULL,
                PRIMARY KEY (source_id, message_id),
                INDEX adult_published (published_at, source_id, message_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""INSERT IGNORE INTO adult_video_catalog_v2
                (source_id,message_id,title,duration,has_cover,published_at)
                SELECT %s,message_id,title,duration,has_cover,published_at FROM adult_video_catalog""",
                        (CHANNEL_ID,))
        conn.commit()
    finally:
        conn.close()


def save(source_id, message_id, title, duration, has_cover, published_at):
    if type(source_id) is not int or source_id not in SOURCES:
        raise ValueError("来源频道不合法")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO adult_video_catalog_v2
                (source_id,message_id,title,duration,has_cover,published_at)
                VALUES (%s,%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE title=VALUES(title),duration=VALUES(duration),
                    has_cover=VALUES(has_cover),published_at=VALUES(published_at)""",
                        (source_id, message_id, title, duration, has_cover, published_at))
        conn.commit()
    finally:
        conn.close()


def catalog(query=None, page=1, limit=24, category=None):
    if type(page) is not int or not 1 <= page <= 10000:
        raise ValueError("页码不合法")
    if type(limit) is not int or not 1 <= limit <= 60:
        raise ValueError("每页数量不合法")
    if category is not None and (not isinstance(category, str)
                                 or category not in {str(source) for source in CATALOG_SOURCES}):
        raise ValueError("影片分类不合法")
    conditions, params = ["source_id<>4474230570"], []
    if query:
        conditions.append("title LIKE %s")
        params.append(f"%{query}%")
    if category:
        conditions.append("source_id=%s")
        params.append(int(category))
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS n FROM adult_video_catalog_v2 {where}", params)
            total = cur.fetchone()["n"]
            cur.execute(
                "SELECT source_id,message_id,title,duration,has_cover FROM adult_video_catalog_v2 "
                f"{where} ORDER BY published_at DESC,source_id DESC,message_id DESC LIMIT %s OFFSET %s",
                [*params, limit, (page - 1) * limit],
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return {
        "items": [{
            "id": f"{row['source_id']}:{row['message_id']}",
            "title": row["title"],
            "duration": row["duration"],
            "category": SOURCES[row["source_id"]][0],
            "cover": f"adult-cover/{row['source_id']}/{row['message_id']}" if row["has_cover"] else None,
            "url": f"https://t.me/{SOURCES[row['source_id']][1]}/{row['message_id']}",
        } for row in rows],
        "categories": [{"id": str(source), "name": label} for source, (label, _) in CATALOG_SOURCES.items()],
        "total": total,
        "page": page,
        "has_more": page * limit < total,
    }


def has_cover(message_id, source_id=CHANNEL_ID):
    if type(source_id) is not int or source_id not in CATALOG_SOURCES:
        raise ValueError("来源频道不合法")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT has_cover FROM adult_video_catalog_v2 WHERE source_id=%s AND message_id=%s",
                        (source_id, message_id))
            row = cur.fetchone()
        return bool(row and row["has_cover"])
    finally:
        conn.close()
