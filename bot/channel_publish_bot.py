"""独立频道发布机器人：接收管理员草稿并按持久队列发布。"""
import logging
import os
import re
import time
import uuid
import json
import io
import unicodedata
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import quote

import pymysql
import requests
import telebot
from dotenv import load_dotenv
from PIL import Image, ImageOps, UnidentifiedImageError
from telebot import apihelper, types

import channel_publishing as publishing
from visit_stats import admin_ids

load_dotenv(Path(__file__).resolve().parent / ".env")
logger = logging.getLogger("channel_publish_bot")
INTERVAL = 20


@contextmanager
def worker_lock():
    import msvcrt

    path = publishing.storage_dir() / "worker.lock"
    with path.open("a+b") as lock:
        lock.seek(0, 2)
        if not lock.tell():
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError("频道发布机器人已经运行") from error
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def send_job(bot, job):
    channel = publishing.channel_for_job(job["channel_key"])
    media = job["media"]
    text = publishing.caption(job["title"], job["body"], job["post_id"], bool(media))
    with ExitStack() as stack:
        prepared = []
        for item in media:
            if item["telegram_file_id"]:
                value = item["telegram_file_id"]
            else:
                name = item["file_name"]
                if not name or not re.fullmatch(r"[0-9a-f]{32}\.(?:jpg|jpeg|png|webp|mp4|webm)", name):
                    raise ValueError("媒体文件名称无效")
                value = stack.enter_context((publishing.storage_dir() / name).open("rb"))
            prepared.append((item["kind"], value))
        if not prepared:
            return bot.send_message(channel["chat_id"], text, disable_web_page_preview=True).message_id
        if len(prepared) == 1:
            kind, value = prepared[0]
            if kind == "photo":
                return bot.send_photo(channel["chat_id"], value, caption=text).message_id
            return bot.send_video(channel["chat_id"], value, caption=text).message_id
        album = []
        for index, (kind, value) in enumerate(prepared):
            cls = types.InputMediaPhoto if kind == "photo" else types.InputMediaVideo
            album.append(cls(value, caption=text if index == 0 else None))
        result = bot.send_media_group(channel["chat_id"], album)
        if len(result) != len(prepared):
            raise RuntimeError("Telegram 返回的媒体组不完整")
        return result[0].message_id


def download_media(bot, item, limit):
    info = bot.get_file(item["telegram_file_id"])
    if not info.file_path:
        raise ValueError("Telegram 媒体暂不可下载")
    if info.file_size and info.file_size > limit:
        raise ValueError(f"媒体超过{limit // (1024 * 1024)} MB限制")
    url = f"https://api.telegram.org/file/bot{bot.token}/{quote(info.file_path, safe='/')}"
    data = io.BytesIO()
    with requests.get(url, stream=True, timeout=(5, 30)) as response:
        if response.status_code == 429:
            try:
                retry = int(response.headers.get("Retry-After", "60"))
            except ValueError:
                retry = 60
            publishing.set_cooldown(time.time() + max(120, retry + 60))
        response.raise_for_status()
        for chunk in response.iter_content(chunk_size=65536):
            data.write(chunk)
            if data.tell() > limit:
                raise ValueError(f"媒体超过{limit // (1024 * 1024)} MB限制")
    return data.getvalue()


def cache_photo(bot, item):
    data = io.BytesIO(download_media(bot, item, publishing.MAX_PHOTO))
    data.seek(0)
    with Image.open(data) as image:
        if image.format not in {"JPEG", "PNG", "WEBP"} or image.width * image.height > 25_000_000:
            raise ValueError("图片格式或尺寸无效")
        image = ImageOps.exif_transpose(image)
        image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        image.convert("RGB").save(output, format="JPEG", quality=88)
    path = publishing.storage_dir() / f"{publishing.valid_id(item['id'])}.preview.jpg"
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as file:
            file.write(output.getvalue())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def recommendation_video_turn(bot):
    deadline = max(float(publishing.read_setting("not_before", "0")),
                   float(publishing.read_setting("channel_scan_not_before", "0")),
                   float(publishing.read_setting("photo_not_before", "0")))
    if deadline > time.time():
        return
    item = publishing.pending_recommendation_video()
    if not item:
        return
    publishing.write_setting("photo_not_before", str(time.time() + INTERVAL))
    publishing.write_setting("channel_scan_not_before", str(time.time() + INTERVAL))
    try:
        import venue_recommendations
        raw = download_media(bot, item, venue_recommendations.MAX_MEDIA_BYTES)
        if len(raw) >= 12 and raw[4:8] == b"ftyp":
            extension = "mp4"
        elif raw.startswith(b"\x1a\x45\xdf\xa3"):
            extension = "webm"
        else:
            raise ValueError("转发视频格式不支持推荐，请重新上传")
        name = f"{publishing.valid_id(item['id'])}.recommendation.{extension}"
        path = publishing.storage_dir() / name
        temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as file:
                file.write(raw)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    except apihelper.ApiTelegramException as error:
        publishing.finish_recommendation_video(item["id"], error=f"Telegram 错误 {error.error_code}，请检查机器人日志")
        if error.error_code == 429:
            raise
        logger.error("推荐视频准备失败：Telegram %s", error.error_code)
    except ValueError as error:
        publishing.finish_recommendation_video(item["id"], error=str(error))
        logger.error("推荐视频准备失败：%s", type(error).__name__)
    except (apihelper.ApiException, requests.RequestException, OSError) as error:
        publishing.finish_recommendation_video(item["id"], error="视频准备失败，请检查发布机器人日志")
        logger.error("推荐视频准备失败：%s", type(error).__name__)
    else:
        publishing.finish_recommendation_video(item["id"], name=name)


def photo_turn(bot):
    deadline = max(float(publishing.read_setting("not_before", "0")),
                   float(publishing.read_setting("channel_scan_not_before", "0")),
                   float(publishing.read_setting("photo_not_before", "0")))
    if deadline > time.time():
        return
    item = publishing.pending_photo()
    if not item:
        return
    publishing.write_setting("photo_not_before", str(time.time() + INTERVAL))
    publishing.write_setting("channel_scan_not_before", str(time.time() + INTERVAL))
    try:
        cache_photo(bot, item)
    except apihelper.ApiTelegramException as error:
        publishing.finish_photo(item["id"], f"Telegram 错误 {error.error_code}")
        if error.error_code == 429:
            raise
        logger.error("图片准备失败：Telegram %s", error.error_code)
    except (apihelper.ApiException, requests.RequestException, OSError, ValueError, UnidentifiedImageError,
            Image.DecompressionBombError) as error:
        publishing.finish_photo(item["id"], "图片准备失败，请检查发布机器人日志")
        logger.error("图片准备失败：%s", type(error).__name__)
    else:
        publishing.finish_photo(item["id"])


def delivery_turn(bot):
    deadline = max(float(publishing.read_setting("not_before", "0")),
                   float(publishing.read_setting("channel_scan_not_before", "0")))
    if deadline > time.time():
        return
    job = publishing.claim_job()
    if not job:
        return
    try:
        message_id = send_job(bot, job)
    except apihelper.ApiTelegramException as error:
        if error.error_code == 429:
            retry = error.result_json.get("parameters", {}).get("retry_after", 60)
            wait = max(INTERVAL, int(retry) + 60)
            publishing.finish_job(job, "pending", error="Telegram 限流，等待后重试",
                                  deadline=time.time() + wait)
        elif 400 <= error.error_code < 500:
            publishing.finish_job(job, "failed", error=f"Telegram 拒绝发布：{error.error_code}",
                                  deadline=time.time() + INTERVAL)
        else:
            publishing.finish_job(job, "uncertain", error="Telegram 返回异常，请先核对频道",
                                  deadline=time.time() + INTERVAL)
    except ValueError as error:
        logger.error("发布任务频道或媒体不可用：%s", type(error).__name__)
        publishing.finish_job(job, "failed", error="频道无发布权限或媒体文件不可用，请检查频道和草稿",
                              deadline=time.time() + INTERVAL)
    except (OSError, requests.RequestException, apihelper.ApiException, RuntimeError) as error:
        logger.error("发布结果不明确：%s", type(error).__name__)
        publishing.finish_job(job, "uncertain", error="发布结果不明确，请先核对频道",
                              deadline=time.time() + INTERVAL)
    else:
        publishing.finish_job(job, "sent", message_id=message_id, deadline=time.time() + INTERVAL)


def can_post(member):
    return member.status == "creator" or (member.status == "administrator" and bool(member.can_post_messages))


def channel_picker():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    markup.add(types.KeyboardButton("选择已有频道", request_chat=types.KeyboardButtonRequestChat(
        request_id=1, chat_is_channel=True, bot_is_member=True, request_title=True, request_username=True)))
    return markup


def channel_row_capacity(name):
    width = sum(0 if unicodedata.category(char) in {"Mn", "Me", "Cf"}
                else 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
                for char in name)
    return 3 if width <= 6 else 2 if width <= 14 else 1


def draft_keyboard(post_id, channels, selected):
    markup = types.InlineKeyboardMarkup()
    row = []
    capacity = 3
    for channel in channels:
        marker = "☑" if channel["key"] in selected else "☐"
        button = types.InlineKeyboardButton(f"{marker} {channel['name']}",
                                            callback_data=f"t:{post_id}:{channel['key']}")
        allowed = channel_row_capacity(channel["name"])
        if row and len(row) + 1 > min(capacity, allowed):
            markup.row(*row)
            row, capacity = [], 3
        row.append(button)
        capacity = min(capacity, allowed)
    if row:
        markup.row(*row)
    markup.add(types.InlineKeyboardButton("刷新频道列表", callback_data=f"r:{post_id}"))
    markup.row(types.InlineKeyboardButton("修改标题", callback_data=f"e:{post_id}:title"),
               types.InlineKeyboardButton("修改正文", callback_data=f"e:{post_id}:body"))
    markup.add(types.InlineKeyboardButton("预览并确认", callback_data=f"v:{post_id}"))
    return markup


def show_draft(bot, chat_id, owner, post_id, *, message_id=None):
    draft = publishing.bot_draft(owner, post_id)
    data = publishing.draft_list(owner)
    choice = publishing.bot_choice(owner, post_id)
    selected = choice["selected"]
    total = len(data["channels"])
    text = (f"草稿：{draft['title'] or '未命名'}\n可选 {total} 个频道，已选择 {len(selected)} 个。"
            "\n请选择频道，再预览确认；可刷新频道列表。"
            "\n转发相册请核对完整，至少等待30秒。")
    if not data["channels"]:
        text += "\n暂无已确认有发布权限的频道，请使用 /channels 添加。"
    markup = draft_keyboard(post_id, data["channels"], selected)
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
        except apihelper.ApiTelegramException as error:
            if error.error_code != 400 or "message is not modified" not in error.description.lower():
                raise
    else:
        bot.send_message(chat_id, text, reply_markup=markup)


def handle_callback(bot, call):
    if not call or not call.from_user or call.from_user.id not in admin_ids():
        return
    if not call.message or call.message.chat.type != "private" or call.message.chat.id != call.from_user.id:
        return
    owner, chat_id = call.from_user.id, call.message.chat.id
    parts = (call.data or "").split(":")
    try:
        if len(parts) < 2:
            raise ValueError("操作无效")
        action, post_id = parts[:2]
        publishing.valid_id(post_id)
        if action == "t" and (len(parts) == 3 or len(parts) == 4 and parts[3].isdigit()):
            publishing.bot_choice(owner, post_id, toggle=parts[2])
            bot.answer_callback_query(call.id, "选择已更新")
            show_draft(bot, chat_id, owner, post_id, message_id=call.message.message_id)
            return
        if action == "m" and len(parts) == 3 and parts[2].isdigit():
            bot.answer_callback_query(call.id)
            show_draft(bot, chat_id, owner, post_id, message_id=call.message.message_id)
            return
        if action == "r" and (len(parts) == 2 or len(parts) == 3 and parts[2].isdigit()):
            bot.answer_callback_query(call.id, "已更新频道列表")
            show_draft(bot, chat_id, owner, post_id, message_id=call.message.message_id)
            return
        if action == "e" and len(parts) == 3 and parts[2] in {"title", "body"}:
            publishing.bot_draft(owner, post_id)
            bot.answer_callback_query(call.id)
            label = "标题（最多120字）" if parts[2] == "title" else "正文（最多4000字）"
            sent = bot.send_message(chat_id, f"请回复这条消息，输入新的{label}。", reply_markup=types.ForceReply(selective=True))
            publishing.write_setting(f"bot_edit_{owner}", json.dumps({"id": post_id, "field": parts[2], "message": sent.message_id}))
            return
        if action == "v" and len(parts) == 2:
            draft = publishing.bot_draft(owner, post_id)
            channels = publishing.bot_choice(owner, post_id)["selected"]
            data = {**draft, "channels": channels}
            result = publishing.preview_publish(data, owner)
            nonce = uuid.uuid4().hex[:12]
            preview = {**data, "expected_media_ids": result["media_ids"],
                       "expected_draft": {"title": draft["title"], "body": draft["body"]},
                       "expected_selection": channels, "expected_preview_nonce": nonce, "nonce": nonce}
            publishing.bot_choice(owner, post_id, preview=preview)
            names = {item["key"]: item["name"] for item in publishing.draft_list(owner)["channels"]}
            bot.answer_callback_query(call.id)
            bot.send_message(chat_id, result["caption"], disable_web_page_preview=True)
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("确认发布", callback_data=f"f:{post_id}:{nonce}"))
            markup.add(types.InlineKeyboardButton("返回选择", callback_data=f"m:{post_id}:0"))
            channel_names = "、".join(names.get(key, key) for key in channels)
            if len(channel_names) > 1000:
                channel_names = channel_names[:1000] + "…"
            bot.send_message(chat_id, "以上为频道文字，媒体组说明放在第一条。"
                             f"\n媒体：{len(result['media_ids'])} 个；频道（{len(channels)} 个）：{channel_names}"
                             "\n频道文字过长会截断，小程序保留完整内容。请核对相册完整；确认后小程序立即展示，频道排队发布。",
                             reply_markup=markup)
            return
        if action == "f" and len(parts) == 3:
            choice = publishing.bot_choice(owner, post_id)
            preview = choice["preview"]
            if not preview or preview["nonce"] != parts[2] or preview["channels"] != choice["selected"]:
                raise ValueError("预览已失效，请重新选择并预览")
            publishing.publish(preview, owner)
            bot.answer_callback_query(call.id, "已确认发布")
            bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=None)
            bot.send_message(chat_id, "内容已进入小程序，频道发布已排队。可在小程序查看各频道状态。")
            return
        raise ValueError("操作无效，请重新打开草稿")
    except ValueError as error:
        bot.answer_callback_query(call.id, str(error), show_alert=True)


def handle_message(bot, message, bot_id=None):
    if not message or not message.chat or message.chat.type != "private":
        return
    sender = message.from_user
    if not sender or sender.id not in admin_ids():
        return
    command = (message.text or "").strip().split()[:1]
    if command == ["/start"]:
        bot.send_message(message.chat.id, "转发文字、照片或视频后，可在这里选择频道并确认发布。已有草稿输入 /drafts；添加频道输入 /channels。")
        return
    if command == ["/channels"]:
        bot.send_message(message.chat.id, "请选择机器人已加入的频道，我会核对发布权限。每次选择一个。",
                         reply_markup=channel_picker())
        return
    if command == ["/drafts"]:
        drafts = publishing.draft_list(sender.id)["items"]
        if not drafts:
            bot.send_message(message.chat.id, "暂无草稿，请先转发内容。")
        for draft in drafts[:20]:
            show_draft(bot, message.chat.id, sender.id, draft["id"])
        if len(drafts) > 20:
            bot.send_message(message.chat.id, "这里只显示最近20条草稿，全部草稿可在小程序查看。")
        return
    reply = getattr(message, "reply_to_message", None)
    if reply and message.text:
        setting = publishing.read_setting(f"bot_edit_{sender.id}")
        pending = json.loads(setting) if setting else None
        if pending and pending["message"] == reply.message_id:
            try:
                publishing.update_bot_text(sender.id, pending["id"], pending["field"], message.text)
            except ValueError as error:
                bot.send_message(message.chat.id, str(error) + "，请重新回复原提示。")
                return
            publishing.write_setting(f"bot_edit_{sender.id}", "")
            bot.send_message(message.chat.id, "草稿已更新，请重新选择并预览。")
            show_draft(bot, message.chat.id, sender.id, pending["id"])
            return
    shared = getattr(message, "chat_shared", None)
    if shared:
        if shared.request_id != 1 or not bot_id:
            bot.send_message(message.chat.id, "频道选择无效，请发送 /channels 重试。")
            return
        try:
            member = bot.get_chat_member(shared.chat_id, bot_id)
        except apihelper.ApiTelegramException as error:
            if error.error_code not in (400, 403):
                raise
            bot.send_message(message.chat.id, "无法核对该频道，请确认机器人已加入并有发帖权限后重试。",
                             reply_markup=types.ReplyKeyboardRemove())
            return
        allowed = can_post(member)
        publishing.register_channel(shared.chat_id, shared.title, shared.username, allowed)
        bot.send_message(message.chat.id, "频道已加入可发布列表。" if allowed else "机器人没有该频道的发帖权限，请先在频道中授权。",
                         reply_markup=types.ReplyKeyboardRemove())
        return
    if message.document or message.audio or message.animation or message.voice:
        publishing.reject_incoming_group(message, sender.id)
        bot.send_message(message.chat.id, "暂不支持这种媒体，请转发文字、照片或视频。")
        return
    try:
        draft = publishing.save_incoming(message, sender.id)
    except ValueError as error:
        bot.send_message(message.chat.id, str(error))
        return
    if draft["created"]:
        show_draft(bot, message.chat.id, sender.id, draft["id"])


def candidate_channel_ids():
    from config.channels import LISTEN_CHANNELS
    import channel_text_navigation
    import movies
    import music
    import post_navigation

    return {
        *(int(value) for value in LISTEN_CHANNELS),
        *channel_text_navigation.CHANNELS,
        int(movies.MOVIE_CHANNEL_ID), int(movies.DRAMA_CHANNEL_ID), int(music.MUSIC_CHANNEL_ID),
        post_navigation.CHANNEL_ID, post_navigation.NEWS_CHANNEL_ID, post_navigation.ACTIVITY_CHANNEL_ID,
        post_navigation.FEEDBACK_CHANNEL_ID, post_navigation.VENUE_CHANNEL_ID,
        post_navigation.DELIVERY_CHANNEL_ID, post_navigation.WELFARE_CHANNEL_ID,
    }


def scan_channel_turn(bot, bot_id):
    deadline = max(float(publishing.read_setting("channel_scan_not_before", "0")),
                   float(publishing.read_setting("not_before", "0")))
    if deadline > time.time():
        return
    channel = publishing.pending_channel_candidate()
    if not channel:
        return
    publishing.write_setting("channel_scan_not_before", str(time.time() + INTERVAL))
    try:
        if channel["checked_at"] and channel["can_publish"]:
            chat = bot.get_chat(channel["chat_id"])
            if chat.type != "channel":
                publishing.register_channel(channel["chat_id"], channel["name"], channel["username"], False)
            else:
                publishing.register_channel(chat.id, chat.title, chat.username, True)
        else:
            member = bot.get_chat_member(channel["chat_id"], bot_id)
            allowed = can_post(member)
            publishing.register_channel(channel["chat_id"], channel["name"], channel["username"], allowed,
                                        needs_details=allowed)
    except apihelper.ApiTelegramException as error:
        if error.error_code in (400, 403):
            publishing.register_channel(channel["chat_id"], channel["name"], channel["username"], False)
            return
        raise


def handle_membership(update):
    if update and update.chat.type == "channel":
        publishing.register_channel(update.chat.id, update.chat.title, update.chat.username,
                                    can_post(update.new_chat_member))


def main():
    token = os.environ.get("CHANNEL_PUBLISH_BOT_TOKEN")
    if not token:
        raise RuntimeError("缺少频道发布机器人 Token")
    bot = telebot.TeleBot(token)
    try:
        me = bot.get_me()
        username = (me.username or "").casefold()
        webhook = bot.get_webhook_info().url
    except (requests.RequestException, apihelper.ApiException) as error:
        raise RuntimeError(f"发布机器人连接失败：{type(error).__name__}") from None
    if username != "haotianpdzf_bot":
        raise RuntimeError("频道发布机器人身份不匹配")
    if webhook:
        raise RuntimeError("发布机器人已配置 webhook，不能启动轮询")
    with worker_lock():
        publishing.ensure_tables()
        publishing.seed_channel_candidates(candidate_channel_ids())
        publishing.recover_sending()
        logger.info("频道发布机器人已启动")
        needs_recovery = False
        while True:
            try:
                if needs_recovery:
                    publishing.recover_sending()
                    needs_recovery = False
                delivery_turn(bot)
                update_deadline = float(publishing.read_setting("updates_not_before", "0"))
                if update_deadline > time.time():
                    time.sleep(min(update_deadline - time.time(), 5))
                    continue
                photo_turn(bot)
                recommendation_video_turn(bot)
                scan_channel_turn(bot, me.id)
                offset = int(publishing.read_setting("update_offset", "0"))
                for update in bot.get_updates(offset=offset, timeout=10, long_polling_timeout=5,
                                              allowed_updates=["message", "callback_query", "my_chat_member"]):
                    if update.message:
                        handle_message(bot, update.message, me.id)
                    elif update.callback_query:
                        handle_callback(bot, update.callback_query)
                    elif update.my_chat_member:
                        handle_membership(update.my_chat_member)
                    publishing.write_setting("update_offset", update.update_id + 1)
            except apihelper.ApiTelegramException as error:
                if error.error_code == 429:
                    retry = error.result_json.get("parameters", {}).get("retry_after", 60)
                    publishing.set_cooldown(time.time() + int(retry) + 60)
                logger.error("机器人接收异常：Telegram %s", error.error_code)
                time.sleep(30)
            except (apihelper.ApiException, requests.RequestException, pymysql.MySQLError, OSError) as error:
                needs_recovery = True
                logger.error("机器人接收异常：%s", type(error).__name__)
                time.sleep(30)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
