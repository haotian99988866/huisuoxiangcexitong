"""管理员内容草稿及频道发布队列。"""
import os
import re
import time
import uuid
import logging
import json
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from db import get_conn

MAX_PHOTO = 10 * 1024 * 1024
MAX_VIDEO = 50 * 1024 * 1024
MAX_MEDIA = 10
ALBUM_SETTLE_SECONDS = 30
logger = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def storage_dir():
    root = os.environ.get("LOCALAPPDATA")
    if not root:
        raise RuntimeError("未配置本机媒体存储目录")
    path = Path(root) / "Huisuo" / "channel-publishing"
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_publish_channels (
                channel_key VARCHAR(32) PRIMARY KEY, chat_id BIGINT NOT NULL UNIQUE,
                name VARCHAR(255) NOT NULL, username VARCHAR(64) NULL,
                can_publish BOOLEAN NOT NULL DEFAULT FALSE, checked_at DATETIME(6) NULL,
                next_check DATETIME(6) NULL,
                INDEX publish_channel_check (next_check)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""INSERT IGNORE INTO channel_publish_channels
                (channel_key,chat_id,name,username,can_publish) VALUES
                ('navigation',-1002214279762,'综合导航','haotianyl99988866',TRUE)""")
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_publish_posts (
                id CHAR(32) PRIMARY KEY, owner_id BIGINT NOT NULL,
                title VARCHAR(120) NOT NULL DEFAULT '', body TEXT NOT NULL,
                state VARCHAR(16) NOT NULL, group_key VARCHAR(160) NULL,
                invalid_reason VARCHAR(255) NULL,
                last_received DATETIME(6) NULL, created_at DATETIME(6) NOT NULL,
                updated_at DATETIME(6) NOT NULL,
                UNIQUE KEY publish_group (owner_id,group_key),
                INDEX publish_catalog (state,created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_publish_media (
                id CHAR(32) PRIMARY KEY, post_id CHAR(32) NOT NULL,
                kind VARCHAR(8) NOT NULL, file_name VARCHAR(80) NULL,
                telegram_file_id VARCHAR(512) NULL, source_message BIGINT NULL,
                created_at DATETIME(6) NOT NULL,
                UNIQUE KEY publish_source (post_id,source_message),
                INDEX publish_media_post (post_id,created_at,id),
                FOREIGN KEY (post_id) REFERENCES channel_publish_posts(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_publish_photo_cache (
                media_id CHAR(32) PRIMARY KEY, state VARCHAR(16) NOT NULL,
                next_attempt DATETIME(6) NULL, error VARCHAR(255) NULL,
                FOREIGN KEY (media_id) REFERENCES channel_publish_media(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_publish_recommendation_media (
                media_id CHAR(32) PRIMARY KEY, state VARCHAR(16) NOT NULL,
                file_name VARCHAR(80) NULL, next_attempt DATETIME(6) NULL, error VARCHAR(255) NULL,
                FOREIGN KEY (media_id) REFERENCES channel_publish_media(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_publish_jobs (
                post_id CHAR(32) NOT NULL, channel_key VARCHAR(32) NOT NULL,
                state VARCHAR(16) NOT NULL, message_id BIGINT NULL,
                error VARCHAR(255) NULL, updated_at DATETIME(6) NOT NULL,
                PRIMARY KEY(post_id,channel_key),
                INDEX publish_jobs_state (state,updated_at),
                FOREIGN KEY (post_id) REFERENCES channel_publish_posts(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_publish_settings (
                setting_key VARCHAR(64) PRIMARY KEY, setting_value VARCHAR(255) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_publish_choices (
                post_id CHAR(32) NOT NULL, owner_id BIGINT NOT NULL,
                selected TEXT NOT NULL, preview TEXT NULL,
                PRIMARY KEY (post_id,owner_id),
                FOREIGN KEY (post_id) REFERENCES channel_publish_posts(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_publish_operations (
                post_id CHAR(32) PRIMARY KEY, owner_id BIGINT NOT NULL,
                request_hash CHAR(64) NOT NULL, result JSON NOT NULL,
                FOREIGN KEY (post_id) REFERENCES channel_publish_posts(id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        conn.commit()
    finally:
        conn.close()


def valid_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("内容编号无效")
    return value


def _text(title, body):
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
        raise ValueError("请输入不超过120字的标题")
    if not isinstance(body, str) or len(body) > 4000:
        raise ValueError("正文不能超过4000字")
    return title.strip(), body.strip()


def _channel_url(chat_id, username, message_id):
    if username:
        return f"https://t.me/{username}/{message_id}"
    value = str(chat_id)
    if value.startswith("-100") and value[4:].isdigit():
        return f"https://t.me/c/{value[4:]}/{message_id}"
    raise ValueError("频道地址无效")


def register_channel(chat_id, name, username, can_publish, *, needs_details=False):
    if type(chat_id) is not int or not str(chat_id).startswith("-100"):
        raise ValueError("仅支持 Telegram 频道")
    key = f"tg_{abs(chat_id)}"
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO channel_publish_channels
                (channel_key,chat_id,name,username,can_publish,checked_at,next_check)
                VALUES(%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE
                name=VALUES(name),username=VALUES(username),can_publish=VALUES(can_publish),
                checked_at=VALUES(checked_at),next_check=VALUES(next_check)""",
                        (key, chat_id, (name or str(chat_id))[:255], username, bool(can_publish), _now(),
                         _now() + timedelta(seconds=20) if needs_details else None))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def seed_channel_candidates(chat_ids):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for chat_id in set(chat_ids):
                if type(chat_id) is not int or not str(chat_id).startswith("-100"):
                    continue
                cur.execute("""INSERT IGNORE INTO channel_publish_channels
                    (channel_key,chat_id,name,can_publish,next_check)
                    VALUES(%s,%s,%s,FALSE,%s)""", (f"tg_{abs(chat_id)}", chat_id, str(chat_id), _now()))
            cur.execute("""UPDATE channel_publish_channels SET next_check=%s
                WHERE checked_at IS NULL AND next_check IS NULL""", (_now(),))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def pending_channel_candidate():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT * FROM channel_publish_channels
                WHERE next_check IS NOT NULL AND next_check<=%s
                ORDER BY (can_publish=TRUE AND checked_at IS NOT NULL) DESC,next_check,chat_id LIMIT 1""", (_now(),))
            return cur.fetchone()
    finally:
        conn.close()


def channel_for_job(key):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM channel_publish_channels WHERE channel_key=%s", (key,))
            row = cur.fetchone()
            if not row or not row["can_publish"] or (row["next_check"] and key != "navigation"):
                raise ValueError("频道不存在或没有发布权限")
            return row
    finally:
        conn.close()


def _owned_draft(cur, post_id, owner):
    cur.execute("SELECT * FROM channel_publish_posts WHERE id=%s AND owner_id=%s FOR UPDATE",
                (valid_id(post_id), owner))
    row = cur.fetchone()
    if not row or row["state"] != "draft":
        raise ValueError("草稿不存在或已发布，请刷新后重试")
    return row


def bot_choice(owner, post_id, toggle=None, preview=None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            _owned_draft(cur, post_id, owner)
            cur.execute("""SELECT selected,preview FROM channel_publish_choices
                WHERE post_id=%s AND owner_id=%s FOR UPDATE""", (post_id, owner))
            choice = cur.fetchone()
            selected = json.loads(choice["selected"]) if choice else []
            saved_preview = json.loads(choice["preview"]) if choice and choice["preview"] else None
            if toggle is not None:
                _publish_channels({"channels": [toggle]})
                _check_channels(cur, [toggle])
                selected = [key for key in selected if key != toggle] if toggle in selected else [*selected, toggle]
                saved_preview = None
            if preview is not None:
                if preview["channels"] != selected:
                    raise ValueError("选择的频道已变化，请重新预览")
                saved_preview = preview
            cur.execute("""INSERT INTO channel_publish_choices(post_id,owner_id,selected,preview)
                VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE
                selected=VALUES(selected),preview=VALUES(preview)""",
                        (post_id, owner, json.dumps(selected), json.dumps(saved_preview) if saved_preview else None))
        conn.commit()
        return {"selected": selected, "preview": saved_preview}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _choice(cur, owner, post_id):
    cur.execute("""SELECT selected,preview FROM channel_publish_choices
        WHERE post_id=%s AND owner_id=%s FOR UPDATE""", (post_id, owner))
    row = cur.fetchone()
    return (json.loads(row["selected"]), json.loads(row["preview"]) if row["preview"] else None) if row else ([], None)


def _check_choice(cur, owner, post_id, expected, nonce=None):
    selected, preview = _choice(cur, owner, post_id)
    if selected != expected or (nonce is not None and (not preview or preview.get("nonce") != nonce)):
        raise ValueError("频道选择或预览已在另一端变化，请刷新后重新核对")


def bot_draft(owner, post_id):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            row = _owned_draft(cur, post_id, owner)
            return {"id": row["id"], "title": row["title"], "body": row["body"]}
    finally:
        conn.close()


def update_bot_text(owner, post_id, field, value):
    if field not in {"title", "body"} or not isinstance(value, str):
        raise ValueError("内容无效")
    value = value.strip()
    if field == "title" and (not value or len(value) > 120):
        raise ValueError("请输入不超过120字的标题")
    if field == "body" and len(value) > 4000:
        raise ValueError("正文不能超过4000字")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            _owned_draft(cur, post_id, owner)
            cur.execute(f"UPDATE channel_publish_posts SET {field}=%s,updated_at=%s WHERE id=%s",
                        (value, _now(), post_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_draft(owner):
    post_id, now = uuid.uuid4().hex, _now()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO channel_publish_posts
                (id,owner_id,title,body,state,created_at,updated_at)
                VALUES(%s,%s,'','','draft',%s,%s)""", (post_id, owner, now, now))
        conn.commit()
        return {"id": post_id}
    finally:
        conn.close()


def _media_type(raw, filename):
    extension = Path(filename or "").suffix.lower()
    if extension in {".jpg", ".jpeg", ".png", ".webp"}:
        if len(raw) > MAX_PHOTO:
            raise ValueError("图片不能超过10 MB")
        import io
        try:
            with Image.open(io.BytesIO(raw)) as image:
                if image.format not in {"JPEG", "PNG", "WEBP"}:
                    raise ValueError("图片格式无效")
                image.verify()
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
            raise ValueError("图片文件无法读取") from error
        return "photo", extension
    if extension in {".mp4", ".webm"}:
        if len(raw) > MAX_VIDEO:
            raise ValueError("视频不能超过50 MB")
        if not (extension == ".mp4" and len(raw) >= 12 and raw[4:8] == b"ftyp"
                or extension == ".webm" and raw.startswith(b"\x1a\x45\xdf\xa3")):
            raise ValueError("视频文件格式无效")
        return "video", extension
    raise ValueError("仅支持 JPG、PNG、WebP、MP4 和 WebM")


def add_upload(post_id, owner, raw, filename):
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_VIDEO:
        raise ValueError("媒体文件为空或超过50 MB")
    kind, ext = _media_type(raw, filename)
    media_id = uuid.uuid4().hex
    name = media_id + ext
    path = storage_dir() / name
    conn = get_conn()
    wrote_file = False
    committing = False
    try:
        with conn.cursor() as cur:
            _owned_draft(cur, post_id, owner)
            cur.execute("SELECT COUNT(*) AS n FROM channel_publish_media WHERE post_id=%s", (post_id,))
            if cur.fetchone()["n"] >= MAX_MEDIA:
                raise ValueError("每条内容最多添加10个媒体")
            with path.open("xb") as file:
                wrote_file = True
                file.write(raw)
            cur.execute("""INSERT INTO channel_publish_media
                (id,post_id,kind,file_name,created_at) VALUES(%s,%s,%s,%s,%s)""",
                        (media_id, post_id, kind, name, _now()))
        committing = True
        conn.commit()
    except Exception:
        conn.rollback()
        if wrote_file and not committing:
            path.unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    return {"id": media_id, "kind": kind}


def draft_list(owner):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT p.* FROM channel_publish_posts p
                WHERE p.owner_id=%s AND p.state='draft' ORDER BY p.updated_at DESC""", (owner,))
            rows = cur.fetchall()
            cur.execute("""SELECT c.post_id,c.selected FROM channel_publish_choices c
                JOIN channel_publish_posts p ON p.id=c.post_id
                WHERE p.owner_id=%s AND p.state='draft' AND c.owner_id=%s""", (owner, owner))
            choices = {item["post_id"]: json.loads(item["selected"]) for item in cur.fetchall()}
            cur.execute("""SELECT m.id,m.post_id,m.kind,m.file_name FROM channel_publish_media m
                JOIN channel_publish_posts p ON p.id=m.post_id
                WHERE p.owner_id=%s AND p.state='draft' ORDER BY m.created_at,m.id""", (owner,))
            media_by_post = {}
            for item in cur.fetchall():
                media_by_post.setdefault(item["post_id"], []).append(
                    {"id": item["id"], "kind": item["kind"], "removable": bool(item["file_name"])})
            items = []
            for row in rows:
                items.append({"id": row["id"], "title": row["title"], "body": row["body"],
                              "media": media_by_post.get(row["id"], []),
                              "selected_channels": choices.get(row["id"], []),
                              "invalid_reason": row["invalid_reason"], "last_received": (
                                  row["last_received"].isoformat() + "Z" if row["last_received"] else None)})
            cur.execute("""SELECT channel_key AS `key`,name FROM channel_publish_channels
                WHERE can_publish=TRUE AND (next_check IS NULL OR channel_key='navigation')
                ORDER BY name,channel_key""")
            return {"items": items, "channels": cur.fetchall()}
    finally:
        conn.close()


def save_draft(data, owner):
    post_id = valid_id(data.get("id"))
    title, body = _text(data.get("title"), data.get("body"))
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            row = _owned_draft(cur, post_id, owner)
            if "expected_draft" in data and data["expected_draft"] != {"title": row["title"], "body": row["body"]}:
                raise ValueError("草稿文字已在另一端变化，请刷新后重新核对")
            if "channels" in data:
                channels = _publish_channels(data, allow_empty=True)
                expected = _publish_channels({"channels": data.get("expected_channels")}, allow_empty=True)
                selected, _ = _choice(cur, owner, post_id)
                if selected != expected:
                    raise ValueError("频道选择已在另一端变化，请刷新后重新核对")
                if channels != selected:
                    if channels:
                        _check_channels(cur, channels)
                    cur.execute("""INSERT INTO channel_publish_choices(post_id,owner_id,selected,preview)
                        VALUES(%s,%s,%s,NULL) ON DUPLICATE KEY UPDATE selected=VALUES(selected),preview=NULL""",
                                (post_id, owner, json.dumps(channels)))
            cur.execute("UPDATE channel_publish_posts SET title=%s,body=%s,updated_at=%s WHERE id=%s",
                        (title, body, _now(), post_id))
        conn.commit()
        return {"ok": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def remove_upload(data, owner):
    post_id, media_id = valid_id(data.get("id")), valid_id(data.get("media_id"))
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            _owned_draft(cur, post_id, owner)
            cur.execute("SELECT file_name FROM channel_publish_media WHERE id=%s AND post_id=%s FOR UPDATE",
                        (media_id, post_id))
            row = cur.fetchone()
            if not row or not row["file_name"]:
                raise ValueError("媒体不存在或不是可移除的上传文件")
            if not re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|jpeg|png|webp|mp4|webm)", row["file_name"]):
                raise RuntimeError("媒体存储记录无效")
            cur.execute("DELETE FROM channel_publish_media WHERE id=%s AND post_id=%s", (media_id, post_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    path = storage_dir() / row["file_name"]
    try:
        path.unlink()
    except OSError as error:
        logger.error("移除媒体文件失败：%s", type(error).__name__)
        return {"ok": True, "warning": "媒体记录已移除，但原文件清理失败，请检查本机日志。"}
    return {"ok": True}


def _publish_channels(data, allow_empty=False):
    channels = data.get("channels")
    if (not isinstance(channels, list) or (not channels and not allow_empty)
            or any(not isinstance(key, str) or not re.fullmatch(r"(?:navigation|tg_[0-9]{1,20})", key) for key in channels)
            or len(channels) != len(set(channels))):
        raise ValueError("请选择有效的发布频道")
    return channels


def _check_channels(cur, channels):
    placeholders = ",".join(["%s"] * len(channels))
    cur.execute(f"""SELECT channel_key FROM channel_publish_channels
        WHERE can_publish=TRUE AND (next_check IS NULL OR channel_key='navigation')
        AND channel_key IN ({placeholders}) FOR UPDATE""", channels)
    if {row["channel_key"] for row in cur.fetchall()} != set(channels):
        raise ValueError("频道不可用或已失去发布权限，请刷新后重新选择")


def _ready_media(cur, post_id, owner):
    row = _owned_draft(cur, post_id, owner)
    if row["last_received"] and _now() < row["last_received"] + timedelta(seconds=ALBUM_SETTLE_SECONDS):
        raise ValueError("媒体组仍在接收，请稍后刷新确认完整后发布")
    if row["invalid_reason"]:
        raise ValueError(row["invalid_reason"])
    cur.execute("SELECT id FROM channel_publish_media WHERE post_id=%s ORDER BY created_at,id", (post_id,))
    return [item["id"] for item in cur.fetchall()]


def preview_publish(data, owner):
    post_id = valid_id(data.get("id"))
    title, body = _text(data.get("title"), data.get("body"))
    channels = _publish_channels(data)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            media_ids = _ready_media(cur, post_id, owner)
            _check_channels(cur, channels)
            if "expected_selection" in data:
                _check_choice(cur, owner, post_id, data["expected_selection"])
                if channels != data["expected_selection"]:
                    raise ValueError("频道选择已变化，请重新预览")
            if "expected_draft" in data:
                cur.execute("SELECT title,body FROM channel_publish_posts WHERE id=%s", (post_id,))
                draft = cur.fetchone()
                if data["expected_draft"] != {"title": draft["title"], "body": draft["body"]}:
                    raise ValueError("草稿内容已变化，请刷新后重新预览")
            return {"title": title, "body": body, "media_ids": media_ids,
                    "caption": caption(title, body, post_id, bool(media_ids))}
    finally:
        conn.close()


def publish(data, owner):
    post_id = valid_id(data.get("id"))
    title, body = _text(data.get("title"), data.get("body"))
    channels = _publish_channels(data)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            media_ids = _ready_media(cur, post_id, owner)
            _check_channels(cur, channels)
            if "expected_selection" in data:
                _check_choice(cur, owner, post_id, data["expected_selection"], data.get("expected_preview_nonce"))
                if channels != data["expected_selection"]:
                    raise ValueError("频道选择已变化，请重新预览")
            expected_draft = data.get("expected_draft")
            if expected_draft is not None:
                cur.execute("SELECT title,body FROM channel_publish_posts WHERE id=%s", (post_id,))
                draft = cur.fetchone()
                if expected_draft != {"title": draft["title"], "body": draft["body"]}:
                    raise ValueError("草稿内容已变化，请重新预览")
            if "expected_media_ids" in data and data["expected_media_ids"] != media_ids:
                raise ValueError("媒体已发生变化，请刷新草稿并重新预览")
            now = _now()
            cur.execute("""UPDATE channel_publish_posts SET title=%s,body=%s,state='published',updated_at=%s
                WHERE id=%s""", (title, body, now, post_id))
            for key in channels:
                cur.execute("""INSERT INTO channel_publish_jobs(post_id,channel_key,state,updated_at)
                    VALUES(%s,%s,'pending',%s)""", (post_id, key, now))
        conn.commit()
        return {"ok": True, "id": post_id}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _unified_payload(data):
    post_id = valid_id(data.get("id"))
    title, body = _text(data.get("title"), data.get("body"))
    to_channels, to_recommendation = data.get("to_channels"), data.get("to_recommendation")
    if type(to_channels) is not bool or type(to_recommendation) is not bool or not (to_channels or to_recommendation):
        raise ValueError("请选择至少一个发布位置")
    channels = _publish_channels(data, allow_empty=not to_channels)
    if not to_channels and channels:
        raise ValueError("未选择频道发布时不能指定目标频道")
    selection = _publish_channels({"channels": data.get("expected_selection")}, allow_empty=True)
    if to_channels and channels != selection:
        raise ValueError("频道选择已变化，请重新预览")
    expected = data.get("expected_draft")
    if not isinstance(expected, dict) or set(expected) != {"title", "body"}:
        raise ValueError("草稿核对信息无效")
    recommendation = data.get("recommendation") if to_recommendation else None
    if to_recommendation:
        if not isinstance(recommendation, dict) or set(recommendation) != {"media_id", "kind", "starts_at", "ends_at"}:
            raise ValueError("推荐设置无效")
        valid_id(recommendation["media_id"])
    return {"id": post_id, "title": title, "body": body, "channels": channels,
            "to_channels": to_channels, "to_recommendation": to_recommendation,
            "expected_selection": selection, "expected_draft": expected, "recommendation": recommendation}


def _prepare_unified_recommendation(payload, owner):
    import venue_recommendations
    details = payload["recommendation"]
    media = recommendation_media(payload["id"], details["media_id"], owner)
    if media["state"] != "ready":
        raise ValueError(media.get("error") or "推荐媒体正在准备，请稍后刷新重试")
    path = media["path"]
    limit = venue_recommendations.MAX_IMAGE_BYTES if media["kind"] == "photo" else venue_recommendations.MAX_MEDIA_BYTES
    with path.open("rb") as file:
        raw = file.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("推荐媒体超过大小限制")
    recommendation = {
        "id": payload["id"], "request_id": payload["id"], "venue_id": 2, "revision": 0,
        "kind": details["kind"], "title": payload["title"], "description": payload["body"],
        "starts_at": details["starts_at"], "ends_at": details["ends_at"],
        "enabled": True, "confirmed": True,
    }
    return venue_recommendations.prepare_save(recommendation, raw, path.name)


def _check_unified_draft(cur, payload, owner):
    media_ids = _ready_media(cur, payload["id"], owner)
    _check_choice(cur, owner, payload["id"], payload["expected_selection"])
    cur.execute("SELECT title,body FROM channel_publish_posts WHERE id=%s", (payload["id"],))
    draft = cur.fetchone()
    if payload["expected_draft"] != {"title": draft["title"], "body": draft["body"]}:
        raise ValueError("草稿内容已变化，请刷新后重新预览")
    if payload["to_channels"]:
        _check_channels(cur, payload["channels"])
    if payload["to_recommendation"] and payload["recommendation"]["media_id"] not in media_ids:
        raise ValueError("推荐媒体已变化，请刷新后重新选择")
    return media_ids


def preview_unified(data, owner):
    payload = _unified_payload(data)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            media_ids = _check_unified_draft(cur, payload, owner)
    finally:
        conn.close()
    if payload["to_recommendation"]:
        _prepare_unified_recommendation(payload, owner)
    return {**payload, "media_ids": media_ids,
            "caption": caption(payload["title"], payload["body"], payload["id"], bool(media_ids))
            if payload["to_channels"] else None}


def publish_unified(data, owner):
    import venue_recommendations
    payload = _unified_payload(data)
    media_ids = data.get("expected_media_ids")
    if data.get("confirmed") is not True or not isinstance(media_ids, list) or any(
            not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{32}", item) for item in media_ids):
        raise ValueError("请先核对内容和媒体并确认发布")
    digest = hashlib.sha256(json.dumps({**payload, "expected_media_ids": media_ids},
                                       sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def replay(cur):
        cur.execute("SELECT owner_id,request_hash,result FROM channel_publish_operations WHERE post_id=%s", (payload["id"],))
        existing = cur.fetchone()
        if existing:
            if existing["owner_id"] != owner or existing["request_hash"] != digest:
                raise ValueError("该草稿已发布或内容已变化，请核对发布状态")
            return {**json.loads(existing["result"]), "replayed": True}
        return None

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            existing = replay(cur)
        if existing:
            return existing
    finally:
        conn.close()
    try:
        prepared = _prepare_unified_recommendation(payload, owner) if payload["to_recommendation"] else None
    except ValueError:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                existing = replay(cur)
            if existing:
                return existing
        finally:
            conn.close()
        raise
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM channel_publish_posts WHERE id=%s AND owner_id=%s FOR UPDATE",
                        (payload["id"], owner))
            if not cur.fetchone():
                raise ValueError("草稿不存在或无权操作")
            existing = replay(cur)
            if existing:
                return existing
            actual_media = _check_unified_draft(cur, payload, owner)
            if actual_media != media_ids:
                raise ValueError("媒体已发生变化，请刷新草稿并重新预览")
            if prepared:
                venue_recommendations.save_prepared(cur, prepared, owner)
            now = _now()
            state = "published" if payload["to_channels"] else "recommendation"
            cur.execute("UPDATE channel_publish_posts SET state=%s,updated_at=%s WHERE id=%s",
                        (state, now, payload["id"]))
            for key in payload["channels"]:
                cur.execute("""INSERT INTO channel_publish_jobs(post_id,channel_key,state,updated_at)
                    VALUES(%s,%s,'pending',%s)""", (payload["id"], key, now))
            result = {"ok": True, "id": payload["id"], "to_channels": payload["to_channels"],
                      "to_recommendation": payload["to_recommendation"]}
            cur.execute("""INSERT INTO channel_publish_operations(post_id,owner_id,request_hash,result)
                VALUES(%s,%s,%s,%s)""", (payload["id"], owner, digest, json.dumps(result)))
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _serialize(row, jobs):
    urls = [_channel_url(j["chat_id"], j["username"], j["message_id"])
            for j in jobs if j["state"] == "sent" and j["chat_id"] and j["message_id"]]
    return {"id": row["id"], "title": row["title"], "body": row["body"],
            "created_at": row["created_at"].isoformat() + "Z", "media_count": row["media_count"],
            "published_at": row["updated_at"].isoformat() + "Z",
            "channel_url": urls[0] if urls else None}


def public_catalog(post_id=None, page=1):
    if type(page) is not int or not 1 <= page <= 10000:
        raise ValueError("页码无效")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            if post_id:
                cur.execute("""SELECT p.*, (SELECT COUNT(*) FROM channel_publish_media m WHERE m.post_id=p.id)
                    AS media_count FROM channel_publish_posts p WHERE p.id=%s AND p.state='published'""",
                            (valid_id(post_id),))
                rows = [row] if (row := cur.fetchone()) else []
            else:
                cur.execute("""SELECT p.*, (SELECT COUNT(*) FROM channel_publish_media m WHERE m.post_id=p.id)
                    AS media_count FROM channel_publish_posts p WHERE p.state='published'
                    ORDER BY p.updated_at DESC,p.id DESC LIMIT 21 OFFSET %s""", ((page - 1) * 20,))
                rows = cur.fetchall()
            has_more = not post_id and len(rows) > 20
            rows = rows[:20]
            result = []
            for row in rows:
                cur.execute("""SELECT j.*,c.chat_id,c.username FROM channel_publish_jobs j
                    LEFT JOIN channel_publish_channels c ON c.channel_key=j.channel_key WHERE j.post_id=%s""",
                            (row["id"],))
                item = _serialize(row, cur.fetchall())
                cur.execute("""SELECT id,kind FROM channel_publish_media
                    WHERE post_id=%s ORDER BY created_at,id""", (row["id"],))
                item["media"] = [{"id": media["id"], "kind": media["kind"],
                                  "url": f"/channel-publish-photos/{row['id']}/{media['id']}"
                                  if media["kind"] == "photo" else None}
                                 for media in cur.fetchall()]
                result.append(item)
            return result[0] if post_id and result else (
                None if post_id else {"items": result, "page": page, "has_more": has_more})
    finally:
        conn.close()


def public_photo(post_id, media_id):
    post_id, media_id = valid_id(post_id), valid_id(media_id)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT m.file_name,m.telegram_file_id FROM channel_publish_media m
                JOIN channel_publish_posts p ON p.id=m.post_id
                WHERE p.id=%s AND p.state='published' AND m.id=%s AND m.kind='photo'""",
                        (post_id, media_id))
            row = cur.fetchone()
            if not row:
                return None
            name = row["file_name"] or f"{media_id}.preview.jpg"
            if not re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|jpeg|png|webp|preview\.jpg)", name):
                raise RuntimeError("图片存储记录无效")
            path = storage_dir() / name
            if not path.is_file() and row["telegram_file_id"]:
                cur.execute("""UPDATE channel_publish_photo_cache SET state='failed',next_attempt=%s,
                    error='本地图片缺失' WHERE media_id=%s AND state='ready'""", (_now(), media_id))
                conn.commit()
            return path
    finally:
        conn.close()


def draft_photo(post_id, media_id, owner):
    post_id, media_id = valid_id(post_id), valid_id(media_id)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT m.file_name,m.telegram_file_id FROM channel_publish_media m
                JOIN channel_publish_posts p ON p.id=m.post_id
                WHERE p.id=%s AND p.owner_id=%s AND p.state='draft' AND m.id=%s AND m.kind='photo'""",
                        (post_id, owner, media_id))
            row = cur.fetchone()
            if not row:
                raise ValueError("草稿照片不存在或无权查看")
            name = row["file_name"] or f"{media_id}.preview.jpg"
            if not re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|jpeg|png|webp|preview\.jpg)", name):
                raise RuntimeError("图片存储记录无效")
            path = storage_dir() / name
            if path.is_file():
                return path
            if not row["telegram_file_id"]:
                raise FileNotFoundError("上传照片文件不存在")
            cur.execute("""INSERT INTO channel_publish_photo_cache(media_id,state,next_attempt,error)
                VALUES(%s,'queued',%s,NULL) ON DUPLICATE KEY UPDATE
                next_attempt=IF(state='ready',VALUES(next_attempt),next_attempt),
                state=IF(state='ready','queued',state)""", (media_id, _now()))
        conn.commit()
        return None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def recommendation_media(post_id, media_id, owner):
    post_id, media_id = valid_id(post_id), valid_id(media_id)
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            _owned_draft(cur, post_id, owner)
            cur.execute("""SELECT m.kind,m.file_name,m.telegram_file_id,c.state,c.file_name AS cached_name,c.error
                FROM channel_publish_media m LEFT JOIN channel_publish_recommendation_media c ON c.media_id=m.id
                WHERE m.id=%s AND m.post_id=%s""", (media_id, post_id))
            row = cur.fetchone()
            if not row:
                raise ValueError("所选推荐媒体不存在")
            if row["file_name"]:
                name = row["file_name"]
            elif row["kind"] == "photo":
                name = f"{media_id}.preview.jpg"
            else:
                name = row["cached_name"]
            if name and not re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|jpeg|png|webp|mp4|webm|preview\.jpg|recommendation\.(?:mp4|webm))", name):
                raise RuntimeError("推荐媒体存储记录无效")
            path = storage_dir() / name if name else None
            if path and path.is_file():
                import venue_recommendations
                limit = venue_recommendations.MAX_IMAGE_BYTES if row["kind"] == "photo" else venue_recommendations.MAX_MEDIA_BYTES
                if path.stat().st_size > limit:
                    raise ValueError(f"推荐{'照片不能超过5MB' if row['kind'] == 'photo' else '视频不能超过20MB'}，请选择其他媒体")
                return {"state": "ready", "path": path, "kind": row["kind"]}
            if not row["telegram_file_id"]:
                raise ValueError("推荐媒体文件不存在，请重新上传")
            if row["kind"] == "photo":
                cur.execute("""INSERT INTO channel_publish_photo_cache(media_id,state,next_attempt,error)
                    VALUES(%s,'queued',%s,NULL) ON DUPLICATE KEY UPDATE
                    next_attempt=IF(state='ready',VALUES(next_attempt),next_attempt),
                    state=IF(state='ready','queued',state)""", (media_id, _now()))
                cur.execute("SELECT state,error FROM channel_publish_photo_cache WHERE media_id=%s", (media_id,))
                state = cur.fetchone()
            else:
                cur.execute("""INSERT INTO channel_publish_recommendation_media(media_id,state,next_attempt)
                    VALUES(%s,'queued',%s) ON DUPLICATE KEY UPDATE
                    next_attempt=IF(state='ready',VALUES(next_attempt),next_attempt),
                    state=IF(state='ready','queued',state)""", (media_id, _now()))
                cur.execute("SELECT state,error FROM channel_publish_recommendation_media WHERE media_id=%s", (media_id,))
                state = cur.fetchone()
        conn.commit()
        return {"state": state["state"], "error": state["error"], "kind": row["kind"]}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def pending_recommendation_video():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT m.id,m.telegram_file_id FROM channel_publish_recommendation_media c
                JOIN channel_publish_media m ON m.id=c.media_id
                JOIN channel_publish_posts p ON p.id=m.post_id
                WHERE p.state='draft' AND m.kind='video' AND m.telegram_file_id IS NOT NULL
                  AND c.state IN ('queued','failed') AND c.next_attempt<=%s
                ORDER BY c.next_attempt,m.created_at,m.id LIMIT 1""", (_now(),))
            return cur.fetchone()
    finally:
        conn.close()


def finish_recommendation_video(media_id, name=None, error=None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE channel_publish_recommendation_media SET state=%s,file_name=%s,next_attempt=%s,error=%s
                WHERE media_id=%s""", ("failed" if error else "ready", name,
                                       _now() + timedelta(hours=1) if error else None, error, valid_id(media_id)))
        conn.commit()
    finally:
        conn.close()


def pending_photo():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT m.id,m.telegram_file_id FROM channel_publish_media m
                JOIN channel_publish_posts p ON p.id=m.post_id
                LEFT JOIN channel_publish_photo_cache c ON c.media_id=m.id
                WHERE (p.state='published' OR (p.state='draft' AND c.media_id IS NOT NULL))
                  AND m.kind='photo' AND m.file_name IS NULL
                  AND m.telegram_file_id IS NOT NULL
                  AND (c.media_id IS NULL OR (c.state IN ('failed','queued') AND c.next_attempt<=%s))
                ORDER BY (p.state='published') DESC,p.updated_at DESC,m.created_at,m.id LIMIT 1""", (_now(),))
            return cur.fetchone()
    finally:
        conn.close()


def finish_photo(media_id, error=None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO channel_publish_photo_cache(media_id,state,next_attempt,error)
                VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE state=VALUES(state),
                next_attempt=VALUES(next_attempt),error=VALUES(error)""",
                        (valid_id(media_id), "failed" if error else "ready",
                         _now() + timedelta(hours=1) if error else None, error))
        conn.commit()
    finally:
        conn.close()


def caption(title, body, post_id, media):
    link = f"https://t.me/haotianzhaopian_bot?startapp=post_{valid_id(post_id)}"
    suffix = f"\n\n打开小程序查看详情：{link}"
    limit = 1024 if media else 4096
    remaining = limit - len(suffix.encode("utf-16-le")) // 2
    text = title + ("\n\n" + body if body else "")
    while len(text.encode("utf-16-le")) // 2 > remaining:
        text = text[:-1]
    return text.rstrip() + suffix


def save_incoming(message, owner):
    photo = message.photo[-1] if message.photo else None
    video = message.video
    text = (message.caption if photo or video else message.text) or ""
    if len(text) > 4000:
        raise ValueError("转发内容超过4000字，请缩短后重新发送")
    if not photo and not video and not getattr(message, "forward_origin", None) and not getattr(message, "forward_date", None):
        raise ValueError("请转发文字、照片或视频到机器人")
    group = str(message.media_group_id or f"single-{message.message_id}")
    post_id = uuid.uuid4().hex
    now = _now()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM channel_publish_posts WHERE owner_id=%s AND group_key=%s FOR UPDATE",
                        (owner, group))
            post = cur.fetchone()
            created = post is None
            if created:
                first = text.splitlines()[0].strip() if text.strip() else ""
                title = first[:120]
                cur.execute("""INSERT INTO channel_publish_posts
                    (id,owner_id,title,body,state,group_key,last_received,created_at,updated_at)
                    VALUES(%s,%s,%s,%s,'draft',%s,%s,%s,%s)""",
                            (post_id, owner, title, text, group, now, now, now))
            else:
                post_id = post["id"]
                if post["state"] != "draft":
                    raise ValueError("媒体组已发布，迟到的媒体需要人工核对")
                if text and not post["body"]:
                    cur.execute("UPDATE channel_publish_posts SET title=%s,body=%s WHERE id=%s",
                                (text.splitlines()[0].strip()[:120], text, post_id))
            if photo or video:
                cur.execute("SELECT id FROM channel_publish_media WHERE post_id=%s AND source_message=%s",
                            (post_id, message.message_id))
                if not cur.fetchone():
                    cur.execute("SELECT COUNT(*) AS n FROM channel_publish_media WHERE post_id=%s", (post_id,))
                    if cur.fetchone()["n"] >= MAX_MEDIA:
                        cur.execute("""UPDATE channel_publish_posts SET invalid_reason=%s,updated_at=%s
                            WHERE id=%s""", ("媒体组超过10个文件，不能发布残缺内容", now, post_id))
                        conn.commit()
                        raise ValueError("媒体组超过10个文件，不能发布残缺内容")
                    cur.execute("""INSERT INTO channel_publish_media
                        (id,post_id,kind,telegram_file_id,source_message,created_at)
                        VALUES(%s,%s,%s,%s,%s,%s)""",
                                (uuid.uuid4().hex, post_id, "photo" if photo else "video",
                                 (photo or video).file_id, message.message_id, now))
            cur.execute("UPDATE channel_publish_posts SET last_received=%s,updated_at=%s WHERE id=%s",
                        (now, now, post_id))
        conn.commit()
        return {"id": post_id, "created": created}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def reject_incoming_group(message, owner):
    if not message.media_group_id:
        return
    group, now = str(message.media_group_id), _now()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id,state FROM channel_publish_posts WHERE owner_id=%s AND group_key=%s FOR UPDATE",
                        (owner, group))
            row = cur.fetchone()
            reason = "媒体组包含不支持的文件，不能发布残缺内容"
            if row:
                if row["state"] != "draft":
                    raise ValueError("媒体组已发布，迟到的媒体需要人工核对")
                cur.execute("""UPDATE channel_publish_posts SET invalid_reason=%s,last_received=%s,updated_at=%s
                    WHERE id=%s""", (reason, now, now, row["id"]))
            else:
                cur.execute("""INSERT INTO channel_publish_posts
                    (id,owner_id,title,body,state,group_key,invalid_reason,last_received,created_at,updated_at)
                    VALUES(%s,%s,'','','draft',%s,%s,%s,%s,%s)""",
                            (uuid.uuid4().hex, owner, group, reason, now, now, now))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def read_setting(key, default=""):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT setting_value FROM channel_publish_settings WHERE setting_key=%s", (key,))
            row = cur.fetchone()
            return row["setting_value"] if row else default
    finally:
        conn.close()


def write_setting(key, value):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO channel_publish_settings(setting_key,setting_value) VALUES(%s,%s)
                ON DUPLICATE KEY UPDATE setting_value=VALUES(setting_value)""", (key, str(value)))
        conn.commit()
    finally:
        conn.close()


def set_cooldown(deadline):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for key in ("not_before", "updates_not_before"):
                cur.execute("""INSERT INTO channel_publish_settings(setting_key,setting_value) VALUES(%s,%s)
                    ON DUPLICATE KEY UPDATE setting_value=GREATEST(CAST(setting_value AS DECIMAL(20,6)),
                    CAST(VALUES(setting_value) AS DECIMAL(20,6)))""", (key, str(deadline)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def recover_sending():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE channel_publish_jobs SET state='uncertain',
                error='进程中断，发送结果需人工核对',updated_at=%s WHERE state='sending'""", (_now(),))
        conn.commit()
    finally:
        conn.close()


def claim_job():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT j.*,p.title,p.body FROM channel_publish_jobs j
                JOIN channel_publish_posts p ON p.id=j.post_id
                WHERE j.state='pending' ORDER BY j.updated_at,j.post_id LIMIT 1 FOR UPDATE""")
            job = cur.fetchone()
            if not job:
                conn.commit()
                return None
            cur.execute("""UPDATE channel_publish_jobs SET state='sending',updated_at=%s
                WHERE post_id=%s AND channel_key=%s""", (_now(), job["post_id"], job["channel_key"]))
            cur.execute("""INSERT INTO channel_publish_settings(setting_key,setting_value)
                VALUES('not_before',%s) ON DUPLICATE KEY UPDATE setting_value=VALUES(setting_value)""",
                        (str(time.time() + 20),))
            cur.execute("""SELECT * FROM channel_publish_media WHERE post_id=%s
                ORDER BY created_at,id""", (job["post_id"],))
            job["media"] = cur.fetchall()
        conn.commit()
        return job
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finish_job(job, state, *, message_id=None, error=None, deadline=None):
    if state not in {"sent", "pending", "failed", "uncertain"}:
        raise ValueError("发布结果状态无效")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE channel_publish_jobs SET state=%s,message_id=%s,error=%s,updated_at=%s
                WHERE post_id=%s AND channel_key=%s AND state='sending'""",
                        (state, message_id, error, _now(), job["post_id"], job["channel_key"]))
            if cur.rowcount != 1:
                raise RuntimeError("发布任务状态异常")
            if deadline is not None:
                cur.execute("""INSERT INTO channel_publish_settings(setting_key,setting_value)
                    VALUES('not_before',%s) ON DUPLICATE KEY UPDATE setting_value=VALUES(setting_value)""",
                            (str(deadline),))
                if state == "pending":
                    cur.execute("""INSERT INTO channel_publish_settings(setting_key,setting_value)
                        VALUES('updates_not_before',%s) ON DUPLICATE KEY UPDATE setting_value=
                        GREATEST(CAST(setting_value AS DECIMAL(20,6)),CAST(VALUES(setting_value) AS DECIMAL(20,6)))""",
                                (str(deadline),))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def admin_jobs(owner):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT p.id FROM channel_publish_posts p
                JOIN channel_publish_jobs j ON j.post_id=p.id
                WHERE p.owner_id=%s GROUP BY p.id ORDER BY MAX(j.updated_at) DESC LIMIT 20""", (owner,))
            ids = [row["id"] for row in cur.fetchall()]
            if not ids:
                return {"items": []}
            placeholders = ",".join(["%s"] * len(ids))
            cur.execute("""SELECT p.id,p.title,j.channel_key,j.state,j.message_id,j.error,c.name AS channel_name
                FROM channel_publish_jobs j JOIN channel_publish_posts p ON p.id=j.post_id
                LEFT JOIN channel_publish_channels c ON c.channel_key=j.channel_key
                WHERE p.owner_id=%s AND p.id IN (""" + placeholders + """)
                ORDER BY j.updated_at DESC""", (owner, *ids))
            return {"items": [{"id": row["id"], "title": row["title"],
                               "channel": row["channel_name"] or row["channel_key"],
                               "channel_key": row["channel_key"], "state": row["state"],
                               "error": row["error"]} for row in cur.fetchall()]}
    finally:
        conn.close()


def retry_job(data, owner):
    post_id, channel = valid_id(data.get("id")), data.get("channel")
    if data.get("confirmed") is not True or not isinstance(channel, str):
        raise ValueError("请先确认频道没有发布该内容")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT j.state FROM channel_publish_jobs j JOIN channel_publish_posts p ON p.id=j.post_id
                WHERE j.post_id=%s AND j.channel_key=%s AND p.owner_id=%s FOR UPDATE""",
                        (post_id, channel, owner))
            job = cur.fetchone()
            if not job or job["state"] not in {"failed", "uncertain"}:
                raise ValueError("该任务不可重试，请刷新状态")
            _check_channels(cur, [channel])
            cur.execute("""UPDATE channel_publish_jobs SET state='pending',error=NULL,updated_at=%s
                WHERE post_id=%s AND channel_key=%s""", (_now(), post_id, channel))
        conn.commit()
        return {"ok": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
