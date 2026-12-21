"""Administrator-managed destination links for newly generated buttons."""
from datetime import datetime
import hashlib
import json
import logging
import os
import re
import threading
import time
from urllib.parse import urlsplit

import pymysql

from db import get_conn
from visit_stats import admin_ids

logger = logging.getLogger(__name__)

URL_PATTERN = re.compile(
    r"^https://t\.me/(?:\+[A-Za-z0-9_-]{8,}|[A-Za-z][A-Za-z0-9_]{3,}(?:/[1-9][0-9]*)?)$"
)
LABEL_PATTERN = re.compile(r"^[^\n\r]{1,32}$")
CACHE_SECONDS = 2

# Layout stays in code. Each URL has one canonical button name for new content.
SEED_LINKS = (
    ("contact.haotian", "contact", None, 10, "联系昊天", "https://t.me/haotian99988866",
     "新菜单、频道按钮、档案按钮和联系入口"),
    ("bot.main", "contact", None, 20, "昊天机器人", "https://t.me/haotianzhaopian_bot",
     "新菜单、频道按钮、档案按钮和机器人入口"),
    ("nav.home", "contact", None, 30, "西港导航", "https://t.me/haotianyl99988866",
     "导航频道、档案入口、挂底文字和新菜单"),
    ("nav.page", "contact", None, 40, "导航首页", "https://t.me/haotianyl99988866/14548",
     "新闻按钮、会所／外送子菜单和活动导航"),
    ("activity", "info", None, 10, "活动", "https://t.me/haotianhd99988866",
     "主导航频道吉隆坡外送、主导航群新帖"),
    ("feedback", "info", None, 20, "服务反馈", "https://t.me/+zuAAQWyth-xmN2Q1",
     "主导航频道推荐服务、主导航群新帖"),
    ("news", "info", None, 30, "东南亚大事件", "https://t.me/haotiancm99988866",
     "主导航、会所／外送菜单、福利区和文字导航"),
    ("check", "info", None, 40, "查车 / 查证件", "https://t.me/haotianxp999888666",
     "新帖导航、新闻、影视和查车提醒"),
    ("welfare", "info", None, 50, "福利专区", "https://t.me/cryymk",
     "主导航、新闻、会所／外送菜单和文字导航"),
    ("info.jinbian", "info", None, 60, "昊天西港信息服务", "https://t.me/haotianjinbian99988866",
     "主导航频道新帖"),
    ("venue.menu", "venue", None, 10, "西港会所", "https://t.me/wnshs01/22455",
     "主导航、新闻、外送菜单和活动导航"),
    ("venue.home", "venue", None, 20, "西港会所", "https://t.me/wnshs01",
     "主导航频道新帖、查车提醒按钮指向会所频道首页"),
    ("venue.mingxi.massage", "venue", None, 30, "名玺按摩", "https://t.me/nhlg01",
     "会所导航菜单"),
    ("venue.mingxi.pick", "venue", None, 40, "名玺选妃", "https://t.me/mingxi03",
     "会所导航菜单"),
    ("venue.mingxi.ktv", "venue", None, 50, "名玺KTV", "https://t.me/sbhui01",
     "会所导航菜单"),
    ("venue.dalang", "venue", None, 60, "大浪会所", "https://t.me/dlts02",
     "会所导航菜单"),
    ("venue.dihao", "venue", None, 70, "帝豪会所", "https://t.me/dihao02",
     "会所导航菜单"),
    ("venue.wuxiang", "venue", None, 80, "五象会所", "https://t.me/haotianydl99988866",
     "会所导航菜单"),
    ("delivery.menu", "delivery", None, 10, "西港外送", "https://t.me/qihaogg01/24437",
     "主导航、新闻、会所菜单和活动导航"),
    ("delivery.home", "delivery", None, 20, "西港外送", "https://t.me/qihaogg01",
     "主导航频道新帖、查车提醒按钮指向外送频道首页"),
    ("delivery.170", "delivery", None, 30, "170", "https://t.me/haotianws99988866",
     "外送导航菜单"),
    ("delivery.180", "delivery", None, 40, "180", "https://t.me/haotiantk99988866",
     "外送导航菜单"),
    ("delivery.160", "delivery", None, 50, "160", "https://t.me/jinb201",
     "外送导航菜单"),
    ("delivery.kh", "delivery", None, 60, "金边外送", "https://t.me/haotianfl99988866",
     "主导航频道新帖"),
    ("welfare.ai", "welfare", "welfare", 10, "Ai动漫小说", "https://t.me/htwssp",
     "福利专区新帖"),
    ("welfare.music", "welfare", "welfare", 20, "音乐收藏", "https://t.me/haotiandkhy99988866",
     "福利专区新帖"),
    ("welfare.movies", "welfare", "welfare", 30, "电影|电视剧|动漫|动漫|综艺",
     "https://t.me/haotianyingyuan", "福利专区新帖"),
    ("welfare.jp", "welfare", "welfare", 40, "日本高清AV", "https://t.me/rhgqTg",
     "福利专区新帖"),
    ("welfare.us", "welfare", "welfare", 50, "欧美高清AV", "https://t.me/omgqTg",
     "福利专区新帖"),
    ("welfare.kr", "welfare", "welfare", 60, "韩国三级", "https://t.me/hgsjtg",
     "福利专区新帖"),
    ("welfare.cn", "welfare", "welfare", 70, "国产AV", "https://t.me/gcceTg",
     "福利专区新帖"),
    ("welfare.cn.video", "welfare", "welfare", 80, "国产视频", "https://t.me/haotianyl299988866",
     "福利专区新帖"),
    ("welfare.cn.level3", "welfare", "welfare", 90, "国产三级片", "https://t.me/gcsjht",
     "福利专区新帖"),
    ("welfare.model", "welfare", "welfare", 100, "模特私拍", "https://t.me/jpmtTG",
     "福利专区新帖"),
    ("welfare.explore", "welfare", "welfare", 110, "会所探花", "https://t.me/gcthTg",
     "福利专区新帖"),
    ("welfare.anchor", "welfare", "welfare", 120, "网红主播大秀", "https://t.me/dydsjdm",
     "福利专区新帖"),
)
SEED_BY_KEY = {item[0]: item for item in SEED_LINKS}
GROUPS = (
    ("contact", "联系与总入口"),
    ("venue", "会所导航"),
    ("delivery", "外送导航"),
    ("info", "资讯与活动"),
    ("welfare", "昊天西港信息服务"),
)

_schema_lock = threading.Lock()
_tables_ready = False
_cache_lock = threading.Lock()
_cache = None
_cache_at = 0.0

_seed_urls = [item[5] for item in SEED_LINKS]
if len(_seed_urls) != len(set(_seed_urls)):
    raise RuntimeError("Managed link seeds must use unique URLs")


def seed_map():
    return {
        key: {
            "link_key": key,
            "group_key": group,
            "parent_key": parent,
            "sort_order": order,
            "label": label,
            "url": url,
            "used_by": used_by,
            "revision": 0,
            "updated_by": None,
            "updated_at": None,
        }
        for key, group, parent, order, label, url, used_by in SEED_LINKS
    }


def ensure_tables():
    global _tables_ready
    if _tables_ready:
        return
    with _schema_lock:
        if _tables_ready:
            return
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """CREATE TABLE IF NOT EXISTS managed_links (
                        link_key VARCHAR(64) PRIMARY KEY,
                        group_key VARCHAR(32) NOT NULL,
                        parent_key VARCHAR(64) NULL,
                        sort_order INT NOT NULL,
                        label VARCHAR(32) NOT NULL,
                        url VARCHAR(255) NOT NULL,
                        used_by VARCHAR(255) NOT NULL,
                        revision INT NOT NULL DEFAULT 0,
                        updated_by BIGINT NULL,
                        updated_at DATETIME NULL,
                        UNIQUE KEY managed_links_url (url)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
                )
                cur.execute(
                    """CREATE TABLE IF NOT EXISTS managed_link_audit (
                        request_id CHAR(32) PRIMARY KEY,
                        request_hash CHAR(64) NOT NULL,
                        actor_id BIGINT NOT NULL,
                        link_key VARCHAR(64) NOT NULL,
                        before_label VARCHAR(32) NOT NULL,
                        after_label VARCHAR(32) NOT NULL,
                        before_url VARCHAR(255) NOT NULL,
                        after_url VARCHAR(255) NOT NULL,
                        created_at DATETIME NOT NULL,
                        INDEX managed_link_audit_history(link_key, created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
                )
                cur.executemany(
                    """INSERT IGNORE INTO managed_links
                        (link_key, group_key, parent_key, sort_order, label, url, used_by, revision)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, 0)""",
                    [(key, group, parent, order, label, url, used_by)
                     for key, group, parent, order, label, url, used_by in SEED_LINKS],
                )
            conn.commit()
        finally:
            conn.close()
        _tables_ready = True


def invalidate_cache():
    global _cache, _cache_at
    with _cache_lock:
        _cache = None
        _cache_at = 0.0


def snapshot():
    global _cache, _cache_at
    now = time.monotonic()
    with _cache_lock:
        if _cache is not None and now - _cache_at < CACHE_SECONDS:
            return _cache
    try:
        ensure_tables()
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT link_key, group_key, parent_key, sort_order, label, url,
                              used_by, revision, updated_by, updated_at
                       FROM managed_links"""
                )
                rows = {row["link_key"]: row for row in cur.fetchall()}
        finally:
            conn.close()
        data = seed_map()
        for key, row in rows.items():
            if key not in data:
                continue
            data[key] = {
                **data[key],
                "label": row["label"],
                "url": row["url"],
                "revision": row["revision"],
                "updated_by": row["updated_by"],
                "updated_at": str(row["updated_at"]) if row["updated_at"] else None,
            }
        with _cache_lock:
            _cache = data
            _cache_at = time.monotonic()
        return data
    except Exception:
        logger.exception("Managed links unavailable; using seed values")
        return seed_map()


def entry(link_key):
    data = snapshot()
    if link_key not in data:
        raise KeyError(link_key)
    return data[link_key]


def label(link_key):
    return entry(link_key)["label"]


def url(link_key):
    return entry(link_key)["url"]


def _admin(actor_id):
    if actor_id == -1 and os.getenv("LOCAL_ADMIN_DEBUG") == "1":
        return
    if actor_id not in admin_ids():
        raise ValueError("仅平台管理员可管理链接")


def overview(actor_id):
    _admin(actor_id)
    data = snapshot()
    links = sorted(data.values(), key=lambda item: (
        [group for group, _ in GROUPS].index(item["group_key"]),
        item["sort_order"],
        item["link_key"],
    ))
    return {
        "groups": [{"key": key, "label": title} for key, title in GROUPS],
        "links": [
            {
                "link_key": item["link_key"],
                "group_key": item["group_key"],
                "parent_key": item["parent_key"],
                "label": item["label"],
                "url": item["url"],
                "used_by": item["used_by"],
                "revision": item["revision"],
                "updated_at": item["updated_at"],
            }
            for item in links
        ],
    }


def _normalize_url(value):
    if not isinstance(value, str):
        raise ValueError("请填写有效的 Telegram 链接")
    url_value = value.strip()
    parsed = urlsplit(url_value)
    if parsed.scheme != "https" or parsed.netloc != "t.me" or parsed.query or parsed.fragment:
        raise ValueError("链接只接受 https://t.me/ 开头的频道、帖子或邀请地址")
    if not URL_PATTERN.fullmatch(url_value):
        raise ValueError("链接只接受 https://t.me/ 开头的频道、帖子或邀请地址")
    return url_value


def _normalize_label(value):
    if not isinstance(value, str):
        raise ValueError("请填写按钮名称")
    label_value = value.strip()
    if not LABEL_PATTERN.fullmatch(label_value):
        raise ValueError("按钮名称需为 1 至 32 个字符，且不能换行")
    return label_value


def save(data, actor_id):
    from customer_records import RecordConflict

    _admin(actor_id)
    link_key = data.get("link_key")
    revision = data.get("revision")
    request_id = data.get("request_id")
    if not isinstance(link_key, str) or link_key not in SEED_BY_KEY:
        raise ValueError("请选择有效的链接")
    if type(revision) is not int or revision < 0 or data.get("confirmed") is not True:
        raise ValueError("请核对并确认链接变更")
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise ValueError("操作编号无效")
    label_value = _normalize_label(data.get("label"))
    url_value = _normalize_url(data.get("url"))
    digest = hashlib.sha256(
        json.dumps(
            {key: value for key, value in data.items() if key != "init_data"},
            sort_keys=True,
            ensure_ascii=True,
        ).encode()
    ).hexdigest()
    now = datetime.now()
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT request_hash, actor_id FROM managed_link_audit
                   WHERE request_id = %s""",
                (request_id,),
            )
            prior = cur.fetchone()
            if prior:
                if prior["request_hash"] != digest or prior["actor_id"] != actor_id:
                    raise RecordConflict("操作编号已用于其他内容，请刷新核对")
                return {"ok": True, "replayed": True}

            cur.execute(
                """SELECT label, url, revision FROM managed_links
                   WHERE link_key = %s FOR UPDATE""",
                (link_key,),
            )
            current = cur.fetchone()
            if not current:
                raise ValueError("链接尚未初始化，请刷新后重试")
            if revision != current["revision"]:
                raise RecordConflict("链接已被其他管理员更新，请刷新后重试")
            if current["label"] == label_value and current["url"] == url_value:
                return {"ok": True, "unchanged": True, "revision": revision}

            cur.execute(
                "SELECT link_key FROM managed_links WHERE url = %s AND link_key <> %s",
                (url_value, link_key),
            )
            conflict = cur.fetchone()
            if conflict:
                raise ValueError("同一链接只能对应一条记录，请先修改已占用该链接的入口")

            cur.execute(
                """UPDATE managed_links
                   SET label = %s, url = %s, revision = revision + 1,
                       updated_by = %s, updated_at = %s
                   WHERE link_key = %s""",
                (label_value, url_value, actor_id, now, link_key),
            )
            cur.execute(
                """INSERT INTO managed_link_audit
                   (request_id, request_hash, actor_id, link_key, before_label, after_label,
                    before_url, after_url, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (request_id, digest, actor_id, link_key, current["label"], label_value,
                 current["url"], url_value, now),
            )
        conn.commit()
        invalidate_cache()
        return {"ok": True, "revision": revision + 1}
    except pymysql.err.IntegrityError as exc:
        conn.rollback()
        if exc.args[0] == 1062:
            raise RecordConflict("操作编号或链接已存在，请刷新核对") from exc
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
