import html
import logging
import re
import unicodedata

from db import get_conn

logger = logging.getLogger(__name__)

MOVIE_CHANNEL_ID = "-1003920194464"
MOVIE_CHANNEL_USERNAME = "haotianyingyuan"
DRAMA_CHANNEL_ID = "-1004363255088"
DRAMA_CHANNEL_USERNAME = "htwssp"

# 频道导航里的类型;标签命中其中之一就归到该类型
CATEGORY_ALIASES = {
    "短剧": "短剧",
    "电视剧": "电视剧", "剧集": "电视剧",
    "综艺": "综艺",
    "电影": "电影",
    "动漫": "动漫/日漫", "日漫": "动漫/日漫", "国漫": "动漫/日漫", "动画": "动漫/日漫",
    "英剧": "英/美剧", "美剧": "英/美剧", "英美剧": "英/美剧",
    "日韩剧": "日韩剧", "日剧": "日韩剧", "韩剧": "日韩剧",
    "网剧": "网剧",
    "纪录片": "纪录片",
}
CATEGORY_ORDER = ["电视剧", "综艺", "电影", "动漫/日漫", "英/美剧", "日韩剧", "网剧", "纪录片"]
# 没有类型标签时,按剧名关键字指定类型;再没有就看弱标签
SERIES_CATEGORY_KEYWORDS = {
    "蜡笔小新": "动漫/日漫",
    "喜羊羊": "动漫/日漫",
    "爱情公寓": "电视剧",
    "武林外传": "电视剧",
    "医馆笑传": "电视剧",
    "书卷一梦": "电视剧",
}
WEAK_TAG_CATEGORY = {"下饭剧": "电视剧", "追剧": "电视剧"}
DEFAULT_CATEGORY = "其他"
QUALITY_PATTERN = re.compile(r"^(?:4K|8K|2K|1080P?|720P?|蓝光|超清|高清|HDR|杜比.*|国语|粤语|中字|中英.*)$", re.I)
TAG_PATTERN = re.compile(r"#([^\s#]+)")
TITLE_SERIES_PATTERN = re.compile(r"《([^》]+)》")

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS movie_videos (
    channel_id VARCHAR(30) NOT NULL,
    message_id BIGINT NOT NULL,
    title VARCHAR(255) NOT NULL,
    series VARCHAR(255) NOT NULL,
    category VARCHAR(50) NOT NULL,
    tags VARCHAR(500) NOT NULL DEFAULT '',
    duration INT NULL,
    thumb_file_id VARCHAR(255) NULL,
    thumb_url VARCHAR(600) NULL,
    posted_at DATETIME NULL,
    PRIMARY KEY (channel_id, message_id),
    INDEX idx_movie_category (category),
    INDEX idx_movie_series (series(100))
)
"""


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(CREATE_SQL)
            from short_drama_dedupe import CREATE_SQL as DRAMA_VERSIONS_SQL
            cursor.execute(DRAMA_VERSIONS_SQL)
        conn.commit()
    finally:
        conn.close()


def parse_caption(text):
    """解析视频说明的第一行:《剧名》集标题 #4K #剧名 #类型 。返回 None 表示没有可用标题。"""
    text = (text or "").strip()
    first_line = text.split("\n", 1)[0]
    tags = TAG_PATTERN.findall(text)
    title = TAG_PATTERN.sub("", first_line).strip()
    if not title:
        return None

    category = None
    others = []
    for tag in tags:
        if tag in CATEGORY_ALIASES:
            category = category or CATEGORY_ALIASES[tag]
        elif not QUALITY_PATTERN.match(tag):
            others.append(tag)

    match = TITLE_SERIES_PATTERN.search(title)
    if match:
        series = match.group(1).strip()
    elif others:
        series = others[0]
    else:
        series = title
    if not category:
        category = next(
            (cat for key, cat in SERIES_CATEGORY_KEYWORDS.items() if key in series), None
        ) or next((WEAK_TAG_CATEGORY[t] for t in tags if t in WEAK_TAG_CATEGORY), None)
    return {
        "title": title[:255],
        "series": series[:255],
        "category": category or DEFAULT_CATEGORY,
        "tags": ",".join(tags)[:500],
    }


def save_movie(channel_id, message_id, caption, duration=None, thumb_file_id=None,
               thumb_url=None, posted_at=None, file_size=None):
    parsed = parse_caption(caption)
    if not parsed:
        return False
    if str(channel_id) == DRAMA_CHANNEL_ID:
        parsed["category"] = "短剧"
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            if str(channel_id) == DRAMA_CHANNEL_ID:
                from short_drama_dedupe import register
                if not register(cursor, message_id, caption, file_size):
                    conn.commit()
                    logger.info("Deleted short drama not reindexed message=%s", message_id)
                    return True
            cursor.execute(
                """
                INSERT INTO movie_videos
                    (channel_id, message_id, title, series, category, tags, duration,
                     thumb_file_id, thumb_url, posted_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    title = VALUES(title), series = VALUES(series),
                    category = VALUES(category), tags = VALUES(tags),
                    duration = COALESCE(VALUES(duration), duration),
                    thumb_file_id = COALESCE(VALUES(thumb_file_id), thumb_file_id),
                    thumb_url = COALESCE(VALUES(thumb_url), thumb_url),
                    posted_at = COALESCE(VALUES(posted_at), posted_at)
                """,
                (
                    str(channel_id), message_id, parsed["title"], parsed["series"],
                    parsed["category"], parsed["tags"], duration, thumb_file_id,
                    thumb_url, posted_at,
                ),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def save_movie_message(message):
    """频道里新发/编辑的视频帖子入库。返回是否已处理。"""
    channel = str(message.chat.id)
    if channel not in (MOVIE_CHANNEL_ID, DRAMA_CHANNEL_ID):
        return False
    video = getattr(message, "video", None)
    document = getattr(message, "document", None)
    media = video or (document if (document and (document.mime_type or "").startswith("video/")) else None)
    if not media:
        return False
    thumb = getattr(media, "thumbnail", None) or getattr(media, "thumb", None)
    from datetime import datetime
    caption = message.caption or ""
    if channel == DRAMA_CHANNEL_ID:
        from movie_ingest import DRAMA_SOURCE, clean_movie_caption
        try:
            caption = clean_movie_caption(caption, DRAMA_SOURCE)
        except ValueError:
            logger.warning("Short drama channel post ineligible message=%s", message.message_id)
            return False
    return save_movie(
        channel,
        message.message_id,
        caption,
        duration=getattr(media, "duration", None),
        thumb_file_id=getattr(thumb, "file_id", None),
        posted_at=datetime.fromtimestamp(message.date),
        file_size=getattr(media, "file_size", None),
    )


def _post_url(message_id):
    return f"https://t.me/{MOVIE_CHANNEL_USERNAME}/{message_id}"


def _thumb(row):
    if row.get("thumb_file_id"):
        return f"movie-thumb/{row['message_id']}"
    return row.get("thumb_url")


def movie_catalog(category=None, query=None, limit=120, page=1):
    if type(page) is not int or not 1 <= page <= 10000:
        raise ValueError("影视页码不合法")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("影视每次加载数量不合法")
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT category, COUNT(DISTINCT series) AS n FROM movie_videos "
                "WHERE channel_id = %s GROUP BY category", (MOVIE_CHANNEL_ID,)
            )
            counts = {row["category"]: row["n"] for row in cursor.fetchall()}

            conditions, params = ["channel_id = %s"], [MOVIE_CHANNEL_ID]
            if category:
                conditions.append("category = %s")
                params.append(category)
            having_parts, search_params = [], []
            if query:
                for term in query.split():
                    escaped = term.replace("=", "==").replace("%", "=%").replace("_", "=_")
                    like = f"%{escaped}%"
                    having_parts.append(
                        "MAX(series LIKE %s ESCAPE '=' OR title LIKE %s ESCAPE '=' "
                        "OR tags LIKE %s ESCAPE '=') = 1"
                    )
                    search_params.extend([like, like, like])
            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            having = " HAVING " + " AND ".join(having_parts) if having_parts else ""
            cursor.execute(
                f"SELECT COUNT(*) AS n FROM (SELECT series,category FROM movie_videos {where}"
                f" GROUP BY series,category{having}) matching_series", params + search_params)
            matching_total = cursor.fetchone()["n"]
            cursor.execute(
                f"""
                SELECT series, category, COUNT(DISTINCT title) AS episodes,
                       MIN(message_id) AS first_id, MAX(message_id) AS last_id
                FROM movie_videos {where}
                GROUP BY series, category {having}
                ORDER BY last_id DESC,series,category LIMIT %s OFFSET %s
                """,
                params + search_params + [limit, (page - 1) * limit],
            )
            series = cursor.fetchall()

            covers = {}
            if series:
                ids = [row["first_id"] for row in series]
                marks = ",".join(["%s"] * len(ids))
                cursor.execute(
                    f"SELECT message_id, thumb_file_id, thumb_url FROM movie_videos "
                    f"WHERE channel_id = %s AND message_id IN ({marks})",
                    [MOVIE_CHANNEL_ID] + ids,
                )
                covers = {row["message_id"]: _thumb(row) for row in cursor.fetchall()}
    finally:
        conn.close()

    ordered = [name for name in CATEGORY_ORDER if name in counts]
    ordered += sorted(name for name in counts if name not in CATEGORY_ORDER)
    return {
        "categories": [{"name": name, "count": counts[name]} for name in ordered],
        "total": sum(counts.values()),
        "matching_total": matching_total,
        "page": page, "has_more": page * limit < matching_total,
        "series": [
            {
                "name": row["series"],
                "category": row["category"],
                "episodes": row["episodes"],
                "cover": covers.get(row["first_id"]),
                "url": _post_url(row["last_id"]) if row["episodes"] == 1 else None,
            }
            for row in series
        ],
    }


def _episode_number(title):
    title = unicodedata.normalize("NFKC", title)
    if "》" in title:
        title = title.split("》", 1)[1]
    if re.search(r"第\s*[0-9零〇一二两三四五六七八九十百千]+\s*季", title):
        return None
    matches = list(re.finditer(r"第\s*([0-9零〇一二两三四五六七八九十百千]+)\s*[集话話]", title))
    if len(matches) != 1 or re.match(r"\s*[-–—~至到]\s*(?:第\s*)?[0-9零〇一二两三四五六七八九十百千]", title[matches[0].end():]):
        return None
    value = matches[0].group(1)
    if value.isascii() and value.isdigit():
        return int(value)
    digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    units = {"十": 10, "百": 100, "千": 1000}
    if any(char not in digits and char not in units for char in value):
        return None
    if all(char in digits for char in value):
        return int("".join(str(digits[char]) for char in value))
    if not re.fullmatch(r"[一二两三四五六七八九]?千(?:零?[一二两三四五六七八九]百)?(?:零?[一二两三四五六七八九]?十)?(?:零?[一二两三四五六七八九])?|[一二两三四五六七八九]?百(?:零?[一二两三四五六七八九]?十)?(?:零?[一二两三四五六七八九])?|[一二两三四五六七八九]?十(?:[一二两三四五六七八九])?", value):
        return None
    total, digit = 0, 0
    for char in value:
        if char in digits:
            digit = digits[char]
        else:
            total += (digit or 1) * units[char]
            digit = 0
    return total + digit


def movie_episodes(series, limit=500, category=None):
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            # 同一集重复发布时只保留最新一条
            category_filter = " AND category = %s" if category else ""
            params = [MOVIE_CHANNEL_ID, series]
            if category:
                params.append(category)
            params.extend([MOVIE_CHANNEL_ID, series])
            if category:
                params.append(category)
            params.append(limit)
            cursor.execute(
                "SELECT message_id, title, duration, thumb_file_id, thumb_url "
                f"FROM movie_videos WHERE channel_id = %s AND series = %s{category_filter} AND message_id IN ("
                "  SELECT MAX(message_id) FROM movie_videos "
                f"  WHERE channel_id = %s AND series = %s{category_filter} GROUP BY title) "
                "ORDER BY message_id LIMIT %s",
                params,
            )
            rows = cursor.fetchall()
    finally:
        conn.close()
    numbered = sorted(
        (row for row in rows if _episode_number(row["title"]) is not None),
        key=lambda row: _episode_number(row["title"]),
    )
    numbered_iter = iter(numbered)
    ordered = [next(numbered_iter) if _episode_number(row["title"]) is not None else row
               for row in rows]
    return [
        {
            "title": row["title"],
            "episode_number": _episode_number(row["title"]),
            "duration": row["duration"],
            "thumb": _thumb(row),
            "url": _post_url(row["message_id"]),
        }
        for row in ordered
    ]


def short_drama_catalog(query=None, page=1, limit=24):
    if type(page) is not int or page < 1 or page > 10000:
        raise ValueError("短剧页码不合法")
    if type(limit) is not int or not 1 <= limit <= 60:
        raise ValueError("短剧每页数量不合法")
    from short_drama_dedupe import VISIBLE_SQL
    conditions, params = ["channel_id = %s", VISIBLE_SQL], [DRAMA_CHANNEL_ID]
    if query:
        conditions.append("(title LIKE %s OR tags LIKE %s)")
        params.extend([f"%{query}%", f"%{query}%"])
    where = " AND ".join(conditions)
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(f"SELECT COUNT(*) AS n FROM movie_videos WHERE {where}", params)
            total = cursor.fetchone()["n"]
            cursor.execute(
                "SELECT message_id,title,duration,thumb_file_id,thumb_url FROM movie_videos "
                f"WHERE {where} ORDER BY message_id DESC LIMIT %s OFFSET %s",
                [*params, limit, (page - 1) * limit],
            )
            rows = cursor.fetchall()
    finally:
        conn.close()
    return {
        "items": [{
            "id": row["message_id"], "title": row["title"], "duration": row["duration"],
            "cover": (f"short-drama-thumb/{row['message_id']}" if row.get("thumb_file_id")
                      else row.get("thumb_url")),
            "url": f"https://t.me/{DRAMA_CHANNEL_USERNAME}/{row['message_id']}",
        } for row in rows],
        "total": total, "page": page, "has_more": page * limit < total,
    }


def thumb_file_id(message_id, channel_id=MOVIE_CHANNEL_ID):
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT thumb_file_id FROM movie_videos WHERE channel_id = %s AND message_id = %s",
                (channel_id, message_id),
            )
            row = cursor.fetchone()
        return row["thumb_file_id"] if row else None
    finally:
        conn.close()


def plain_text(fragment):
    text = re.sub(r"<br\s*/?>", "\n", fragment or "")
    return html.unescape(re.sub(r"<[^>]+>", "", text))
