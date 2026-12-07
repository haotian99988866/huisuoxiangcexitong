import io
import json
import os
import tempfile
from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image
import pymysql
from dotenv import load_dotenv
from flask import g
from telebot import apihelper, types

import api_server
import channel_publish_bot as worker
import channel_publishing as publishing
import venue_recommendations as recommendations


class PublishingTests(unittest.TestCase):
    def test_caption_preserves_link_and_telegram_utf16_limit(self):
        post_id = "a" * 32
        text = publishing.caption("标题", "😀" * 1200, post_id, True)
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 1024)
        self.assertTrue(text.endswith(f"https://t.me/haotianzhaopian_bot?startapp=post_{post_id}"))

    def test_invalid_upload_rejected_without_storage(self):
        for raw, name in [(b"bad", "x.jpg"), (b"bad", "x.mp4"), (b"bad", "x.exe")]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                publishing._media_type(raw, name)
        image = io.BytesIO()
        Image.new("RGB", (2, 2)).save(image, format="PNG")
        self.assertEqual(publishing._media_type(image.getvalue(), "a.png"), ("photo", ".png"))
        with self.assertRaises(ValueError):
            publishing._media_type(b"x" * (publishing.MAX_VIDEO + 1), "x.mp4")

    def test_invalid_channels_rejected_before_database(self):
        with patch.object(publishing, "get_conn") as connect:
            for value in ([], ["unknown"], [["nested"]], ["navigation", "navigation"]):
                with self.subTest(channels=value), self.assertRaises(ValueError):
                    publishing.publish({"id": "a" * 32, "title": "标题", "body": "",
                                        "channels": value}, 123)
            connect.assert_not_called()

    def test_preview_uses_actual_caption_and_confirmation_rejects_changed_media(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        data = {"id": "a" * 32, "title": " 标题 ", "body": "😀" * 1000, "channels": ["navigation"]}
        with patch.object(publishing, "get_conn", return_value=conn), \
                patch.object(publishing, "_ready_media", return_value=["b" * 32]), \
                patch.object(publishing, "_check_channels"):
            preview = publishing.preview_publish(data, 123)
        self.assertEqual(preview["caption"], publishing.caption("标题", data["body"], data["id"], True))
        self.assertEqual(preview["media_ids"], ["b" * 32])
        with patch.object(publishing, "get_conn", return_value=conn), \
                patch.object(publishing, "_ready_media", return_value=["c" * 32]), \
                patch.object(publishing, "_check_channels"):
            with self.assertRaisesRegex(ValueError, "重新预览"):
                publishing.publish({**data, "expected_media_ids": preview["media_ids"]}, 123)
        cur.execute.assert_not_called()
        conn.rollback.assert_called_once()

    def test_serialization_only_exposes_successful_channel_link(self):
        row = {"id": "a" * 32, "title": "标题", "body": "正文", "created_at": datetime(2026, 12, 1),
               "updated_at": datetime(2026, 12, 2), "media_count": 1}
        pending = {"channel_key": "navigation", "state": "pending", "message_id": None}
        sent = {"channel_key": "navigation", "state": "sent", "message_id": 42,
                "chat_id": -1002214279762, "username": "haotianyl99988866"}
        self.assertIsNone(publishing._serialize(row, [pending])["channel_url"])
        self.assertEqual(publishing._serialize(row, [sent])["channel_url"],
                         "https://t.me/haotianyl99988866/42")
        self.assertEqual(publishing._serialize(row, [sent])["published_at"], "2026-12-02T00:00:00Z")
        self.assertEqual(publishing._serialize(row, [{**sent, "username": None}])["channel_url"],
                         "https://t.me/c/2214279762/42")

    def test_media_group_attaches_link_once_and_retains_all_items(self):
        bot = MagicMock()
        bot.send_media_group.return_value = [SimpleNamespace(message_id=11), SimpleNamespace(message_id=12)]
        job = {"channel_key": "navigation", "post_id": "a" * 32, "title": "标题", "body": "正文",
               "media": [{"kind": "photo", "telegram_file_id": "photo-id"},
                         {"kind": "video", "telegram_file_id": "video-id"}]}
        with patch.object(publishing, "channel_for_job", return_value={"chat_id": -1002214279762}):
            self.assertEqual(worker.send_job(bot, job), 11)
        album = bot.send_media_group.call_args.args[1]
        self.assertEqual(len(album), 2)
        self.assertIsInstance(album[0], types.InputMediaPhoto)
        self.assertIsInstance(album[1], types.InputMediaVideo)
        self.assertIn("startapp=post_", album[0].caption)
        self.assertIsNone(album[1].caption)

    def test_photo_cache_validates_and_saves_image_without_exposing_file_id(self):
        image = io.BytesIO()
        Image.new("RGB", (2500, 1000)).save(image, format="PNG")
        bot = MagicMock(token="private")
        bot.get_file.return_value = SimpleNamespace(file_path="photos/file.jpg", file_size=len(image.getvalue()))
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [image.getvalue()]
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"LOCALAPPDATA": directory}), \
                patch.object(worker.requests, "get", return_value=response):
            worker.cache_photo(bot, {"id": "b" * 32, "telegram_file_id": "private-id"})
            path = publishing.storage_dir() / ("b" * 32 + ".preview.jpg")
            with Image.open(path) as cached:
                self.assertEqual(cached.size, (2048, 819))
                self.assertEqual(cached.format, "JPEG")
        bot.get_file.return_value.file_size = publishing.MAX_PHOTO + 1
        with self.assertRaises(ValueError):
            worker.cache_photo(bot, {"id": "b" * 32, "telegram_file_id": "private-id"})

    def test_photo_worker_respects_cooldown_and_records_failures(self):
        item = {"id": "b" * 32, "telegram_file_id": "private-id"}
        with patch.object(publishing, "read_setting", return_value="120"), \
                patch.object(publishing, "pending_photo") as pending, patch.object(worker.time, "time", return_value=100):
            worker.photo_turn(MagicMock())
            pending.assert_not_called()
        with patch.object(publishing, "read_setting", return_value="0"), \
                patch.object(publishing, "pending_photo", return_value=item), \
                patch.object(publishing, "write_setting") as setting, \
                patch.object(publishing, "finish_photo") as finish, \
                patch.object(worker, "cache_photo", side_effect=ValueError("private")), \
                patch.object(worker.time, "time", return_value=100):
            worker.photo_turn(MagicMock())
        self.assertEqual(setting.call_count, 2)
        finish.assert_called_once_with(item["id"], "图片准备失败，请检查发布机器人日志")

    def test_recommendation_video_download_respects_rate_limit_and_size(self):
        bot = MagicMock(token="private")
        bot.get_file.return_value = SimpleNamespace(file_path="video/file.mp4", file_size=21 * 1024 * 1024)
        item = {"id": "b" * 32, "telegram_file_id": "private-id"}
        with patch.object(worker.requests, "get") as get:
            with self.assertRaisesRegex(ValueError, "超过20 MB"):
                worker.download_media(bot, item, 20 * 1024 * 1024)
            get.assert_not_called()
        bot.get_file.return_value.file_size = 100
        response = MagicMock(status_code=429, headers={"Retry-After": "120"})
        response.__enter__.return_value = response
        response.raise_for_status.side_effect = worker.requests.HTTPError("rate limited")
        with patch.object(worker.requests, "get", return_value=response), \
                patch.object(publishing, "set_cooldown") as cooldown, \
                patch.object(worker.time, "time", return_value=100):
            with self.assertRaises(worker.requests.HTTPError):
                worker.download_media(bot, item, 20 * 1024 * 1024)
        cooldown.assert_called_once_with(280)

    def test_admin_only_accepts_private_messages(self):
        bot = MagicMock()
        message = SimpleNamespace(chat=SimpleNamespace(type="private", id=2),
                                  from_user=SimpleNamespace(id=2))
        with patch.object(worker, "admin_ids", return_value={1}), \
                patch.object(publishing, "save_incoming") as save:
            worker.handle_message(bot, message)
            save.assert_not_called()
            bot.send_message.assert_not_called()

    def test_channel_keyboard_displays_all_channels_in_readable_rows(self):
        post_id = "a" * 32
        names = ["短", "影院", "导航", "名玺水汇按摩", "西港160💲外送",
                 "西港外送妹妹服务反馈登记频道"] + [f"频道 {i}" for i in range(13)]
        channels = [{"key": f"tg_{1000000000000 + i}", "name": name} for i, name in enumerate(names)]
        markup = worker.draft_keyboard(post_id, channels, [channels[4]["key"]])
        rows = [row for row in markup.keyboard if row[0].callback_data.startswith("t:")]
        buttons = [button for row in rows for button in row]
        self.assertEqual([button.callback_data.split(":")[2] for button in buttons],
                         [channel["key"] for channel in channels])
        self.assertEqual([len(row) for row in rows[:3]], [3, 2, 1])
        self.assertTrue(buttons[4].text.startswith("☑"))
        self.assertTrue(all(len(row) <= worker.channel_row_capacity(button.text[2:])
                            for row in rows for button in row))
        self.assertTrue(any(button.callback_data == f"r:{post_id}" for row in markup.keyboard for button in row))

    def test_refresh_channel_list_reports_total_and_ignores_only_unchanged_edit(self):
        post_id = "a" * 32
        channels = [{"key": f"tg_{1000000000000 + i}", "name": f"频道 {i}"} for i in range(19)]
        bot = MagicMock()
        not_modified = apihelper.ApiTelegramException("editMessageText", None, {
            "error_code": 400, "description": "Bad Request: message is not modified",
        })
        bot.edit_message_text.side_effect = not_modified
        with patch.object(publishing, "bot_draft", return_value={"title": "标题"}), \
                patch.object(publishing, "draft_list", return_value={"channels": channels}), \
                patch.object(publishing, "bot_choice", return_value={"selected": []}):
            worker.show_draft(bot, 1, 1, post_id, message_id=2)
        text = bot.edit_message_text.call_args.args[0]
        self.assertIn("可选 19 个频道", text)
        self.assertNotIn("翻页", text)
        bot.edit_message_text.side_effect = apihelper.ApiTelegramException("editMessageText", None, {
            "error_code": 403, "description": "Forbidden",
        })
        with patch.object(publishing, "bot_draft", return_value={"title": "标题"}), \
                patch.object(publishing, "draft_list", return_value={"channels": channels}), \
                patch.object(publishing, "bot_choice", return_value={"selected": []}), \
                self.assertRaises(apihelper.ApiTelegramException):
            worker.show_draft(bot, 1, 1, post_id, message_id=2)

    def test_refresh_and_legacy_callbacks_reload_all_channels(self):
        post_id = "a" * 32
        call = SimpleNamespace(id="1", from_user=SimpleNamespace(id=1),
                               message=SimpleNamespace(chat=SimpleNamespace(type="private", id=1), message_id=2),
                               data=f"r:{post_id}")
        bot = MagicMock()
        with patch.object(worker, "admin_ids", return_value={1}), \
                patch.object(worker, "show_draft") as show:
            for callback in (f"r:{post_id}", f"r:{post_id}:1", f"m:{post_id}:1"):
                call.data = callback
                worker.handle_callback(bot, call)
        self.assertEqual(show.call_count, 3)
        show.assert_called_with(bot, 1, 1, post_id, message_id=2)

    def test_old_and_new_channel_toggle_callbacks_remain_usable(self):
        post_id = "a" * 32
        call = SimpleNamespace(id="1", from_user=SimpleNamespace(id=1),
                               message=SimpleNamespace(chat=SimpleNamespace(type="private", id=1), message_id=2),
                               data="")
        bot = MagicMock()
        with patch.object(worker, "admin_ids", return_value={1}), \
                patch.object(publishing, "bot_choice") as choice, \
                patch.object(worker, "show_draft") as show:
            for callback in (f"t:{post_id}:navigation", f"t:{post_id}:navigation:1"):
                call.data = callback
                worker.handle_callback(bot, call)
        self.assertEqual(choice.call_count, 2)
        choice.assert_called_with(1, post_id, toggle="navigation")
        self.assertEqual(show.call_count, 2)

    def test_only_admin_private_callbacks_can_select_or_publish(self):
        bot = MagicMock()
        call = SimpleNamespace(id="1", from_user=SimpleNamespace(id=2),
                               message=SimpleNamespace(chat=SimpleNamespace(type="private", id=2)),
                               data=f"v:{'a' * 32}")
        with patch.object(worker, "admin_ids", return_value={1}), \
                patch.object(publishing, "preview_publish") as preview:
            worker.handle_callback(bot, call)
        preview.assert_not_called()
        bot.answer_callback_query.assert_not_called()

    def test_channel_scan_respects_spacing_and_verifies_rights(self):
        bot = MagicMock()
        bot.get_chat_member.return_value = SimpleNamespace(status="administrator", can_post_messages=True)
        channel = {"chat_id": -1001234567890, "name": "测试", "username": None,
                   "checked_at": None, "can_publish": False}
        with patch.object(publishing, "read_setting", return_value="0"), \
                patch.object(publishing, "pending_channel_candidate", return_value=channel), \
                patch.object(publishing, "write_setting") as setting, \
                patch.object(publishing, "register_channel") as register, patch.object(worker.time, "time", return_value=100):
            worker.scan_channel_turn(bot, 123)
        setting.assert_called_once_with("channel_scan_not_before", "120")
        register.assert_called_once_with(channel["chat_id"], "测试", None, True, needs_details=True)

    def test_delivery_waits_on_rate_limit_and_never_blindly_retries_uncertain(self):
        job = {"post_id": "a" * 32, "channel_key": "navigation"}
        error = apihelper.ApiTelegramException("sendMessage", None, {
            "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 25},
        })
        with patch.object(publishing, "read_setting", return_value="0"), \
                patch.object(publishing, "claim_job", return_value=job), \
                patch.object(worker, "send_job", side_effect=error), \
                patch.object(publishing, "finish_job") as finish, patch.object(worker.time, "time", return_value=100):
            worker.delivery_turn(MagicMock())
        self.assertEqual(finish.call_args.args, (job, "pending"))
        self.assertEqual(finish.call_args.kwargs["deadline"], 185)
        with patch.object(publishing, "read_setting", return_value="0"), \
                patch.object(publishing, "claim_job", return_value=job), \
                patch.object(worker, "send_job", side_effect=OSError()), \
                patch.object(publishing, "finish_job") as finish:
            worker.delivery_turn(MagicMock())
        self.assertEqual(finish.call_args.args, (job, "uncertain"))


class PublishingApiTests(unittest.TestCase):
    def setUp(self):
        self.client = api_server.app.test_client()

    def test_public_detail_requires_id_and_tenant_is_blocked(self):
        response = self.client.post("/webhook", json={"action": "get_published_post"})
        self.assertEqual(response.status_code, 400)
        with patch.object(publishing, "public_catalog", return_value={"items": [], "has_more": False}):
            response = self.client.post("/webhook", json={"action": "get_published_posts"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["items"], [])
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        from api.webhook import _channel_published_read
        with api_server.app.test_request_context():
            g.tenant = {"slug": "tenant"}
            result = _channel_published_read({}, detail=False)
            self.assertEqual(result[1], 403)

    def test_admin_write_requires_signed_identity(self):
        with patch.dict("os.environ", {"LOCAL_ADMIN_DEBUG": "0"}):
            for action in ("admin_channel_publish_create", "admin_channel_publish_preview", "admin_channel_publish_photo",
                           "admin_channel_publish_unified_confirm", "admin_channel_publish_recommendation_media"):
                response = self.client.post("/webhook", json={"action": action})
                self.assertEqual(response.status_code, 401)

    def test_photo_endpoint_only_serves_validated_published_photo(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "photo.jpg"
            path.write_bytes(b"image")
            with patch.object(publishing, "public_photo", return_value=path):
                response = self.client.get(f"/channel-publish-photos/{'a' * 32}/{'b' * 32}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, b"image")
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                response.close()
            with patch.object(publishing, "public_photo", return_value=None):
                self.assertEqual(self.client.get(f"/channel-publish-photos/{'a' * 32}/{'b' * 32}").status_code, 404)
            with patch.object(publishing, "public_photo", return_value=path.with_name("missing.jpg")):
                self.assertEqual(self.client.get(f"/channel-publish-photos/{'a' * 32}/{'b' * 32}").status_code, 503)

    def test_signed_admin_preview_uses_authenticated_owner(self):
        from test_admin_console import signed
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "test-token", "ADMIN_USER_IDS": "123"}), \
                patch.object(publishing, "preview_publish", return_value={"caption": "预览", "media_ids": []}) as preview:
            response = self.client.post("/webhook", json={"action": "admin_channel_publish_preview", "init_data": signed()})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(preview.call_args.args[1], 123)

    def test_draft_photo_requires_owner_and_serves_private_blob(self):
        from pathlib import Path
        from test_admin_console import signed
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "photo.jpg"
            path.write_bytes(b"image")
            with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "test-token", "ADMIN_USER_IDS": "123"}), \
                    patch.object(publishing, "draft_photo", return_value=path) as photo:
                response = self.client.post("/webhook", json={
                    "action": "admin_channel_publish_photo", "id": "a" * 32,
                    "media_id": "b" * 32, "init_data": signed(),
                })
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, b"image")
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            photo.assert_called_once_with("a" * 32, "b" * 32, 123)
            response.close()

    def test_signed_admin_upload_uses_dedicated_multipart_endpoint(self):
        from test_admin_console import signed
        image = io.BytesIO()
        Image.new("RGB", (4, 4)).save(image, format="PNG")
        image.seek(0)
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "test-token", "ADMIN_USER_IDS": "123"}), \
                patch.object(publishing, "add_upload", return_value={"id": "b" * 32, "kind": "photo"}) as add:
            response = self.client.post("/admin-channel-publish-upload", data={
                "payload": json.dumps({"id": "a" * 32, "init_data": signed()}),
                "media": (image, "image.png"),
            }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(add.call_args.args[0:2], ("a" * 32, 123))
        self.assertEqual(response.json["kind"], "photo")


@unittest.skipUnless(os.getenv("PUBLISH_TEST_DATABASE"), "requires an isolated test database")
class PublishingDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        load_dotenv("bot/.env")
        cls.database = os.environ["PUBLISH_TEST_DATABASE"]
        if not cls.database.startswith("channel_publish_test_"):
            raise RuntimeError("test database name is unsafe")
        def connect():
            return pymysql.connect(
                host=os.getenv("DB_HOST", "127.0.0.1"),
                port=int(os.getenv("DB_PORT", "3306")),
                user=os.getenv("DB_USER", "root"),
                password=os.getenv("DB_PASSWORD", ""),
                database=cls.database, charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
            )
        cls.database_patch = patch.object(publishing, "get_conn", side_effect=connect)
        cls.database_patch.start()
        cls.recommendation_database_patch = patch.object(recommendations, "get_conn", side_effect=connect)
        cls.recommendation_database_patch.start()
        publishing.ensure_tables()
        recommendations.ensure_tables()

    @classmethod
    def tearDownClass(cls):
        cls.database_patch.stop()
        cls.recommendation_database_patch.stop()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.local = patch.dict(os.environ, {"LOCALAPPDATA": self.directory.name})
        self.local.start()

    def tearDown(self):
        self.local.stop()
        self.directory.cleanup()

    def test_create_upload_confirm_claim_and_public_delivery(self):
        owner = 7651
        post_id = publishing.create_draft(owner)["id"]
        image = io.BytesIO()
        Image.new("RGB", (4, 4)).save(image, format="PNG")
        publishing.add_upload(post_id, owner, image.getvalue(), "image.png")
        publishing.save_draft({"id": post_id, "title": "标题", "body": "正文"}, owner)
        draft = next(item for item in publishing.draft_list(owner)["items"] if item["id"] == post_id)
        self.assertEqual(len(draft["media"]), 1)
        data = {"id": post_id, "title": "标题", "body": "正文", "channels": ["navigation"]}
        preview = publishing.preview_publish(data, owner)
        self.assertEqual(preview["media_ids"], [draft["media"][0]["id"]])
        self.assertEqual(preview["caption"], publishing.caption("标题", "正文", post_id, True))
        with self.assertRaises(ValueError):
            publishing.preview_publish(data, owner + 1)
        with self.assertRaisesRegex(ValueError, "重新预览"):
            publishing.publish({**data, "expected_media_ids": []}, owner)
        with self.assertRaises(ValueError):
            publishing.publish(data, owner + 1)
        publishing.publish({**data, "expected_media_ids": preview["media_ids"]}, owner)
        self.assertIsNone(publishing.public_catalog(post_id)["channel_url"])
        public = publishing.public_catalog(post_id)
        self.assertEqual(public["media"][0]["kind"], "photo")
        self.assertNotIn("telegram_file_id", public["media"][0])
        self.assertTrue(publishing.public_photo(post_id, public["media"][0]["id"]).is_file())
        self.assertIsNone(publishing.public_photo("f" * 32, public["media"][0]["id"]))
        job = publishing.claim_job()
        self.assertEqual(job["post_id"], post_id)
        self.assertEqual(len(job["media"]), 1)
        publishing.finish_job(job, "sent", message_id=121, deadline=123)
        self.assertEqual(publishing.public_catalog(post_id)["channel_url"],
                         "https://t.me/haotianyl99988866/121")
        self.assertEqual(publishing.read_setting("not_before"), "123")

    def test_interrupted_send_requires_explicit_owner_confirmation(self):
        owner = 7653
        post_id = publishing.create_draft(owner)["id"]
        data = {"id": post_id, "title": "标题", "body": "", "channels": ["navigation"]}
        publishing.publish(data, owner)
        job = publishing.claim_job()
        publishing.recover_sending()
        self.assertEqual(publishing.admin_jobs(owner)["items"][0]["state"], "uncertain")
        with self.assertRaises(ValueError):
            publishing.retry_job({"id": post_id, "channel": "navigation", "confirmed": False}, owner)
        with self.assertRaises(ValueError):
            publishing.retry_job({"id": post_id, "channel": "navigation", "confirmed": True}, owner + 1)
        publishing.retry_job({"id": post_id, "channel": "navigation", "confirmed": True}, owner)
        self.assertEqual(publishing.claim_job()["post_id"], job["post_id"])
        publishing.recover_sending()

    def test_published_telegram_photo_enters_cache_queue_but_draft_does_not(self):
        owner = 7660
        message = SimpleNamespace(photo=[SimpleNamespace(file_id="photo-id")], video=None,
                                  caption="标题", text=None, media_group_id=None, message_id=987)
        post_id = publishing.save_incoming(message, owner)["id"]
        self.assertIsNone(publishing.pending_photo())
        conn = publishing.get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE channel_publish_posts SET last_received=DATE_SUB(UTC_TIMESTAMP(),INTERVAL 60 SECOND) WHERE id=%s", (post_id,))
            conn.commit()
        finally:
            conn.close()
        publishing.publish({"id": post_id, "title": "标题", "body": "", "channels": ["navigation"]}, owner)
        photo = publishing.pending_photo()
        self.assertEqual(photo["telegram_file_id"], "photo-id")
        publishing.finish_photo(photo["id"], "temporary failure")
        self.assertIsNone(publishing.pending_photo())
        publishing.finish_photo(photo["id"])
        self.assertIsNone(publishing.pending_photo())

    def test_album_replay_and_oversize_group_cannot_publish(self):
        owner = 7652
        def message(ident):
            return SimpleNamespace(photo=[SimpleNamespace(file_id=f"photo-{ident}")], video=None,
                                   caption="相册" if ident == 1 else "", text=None,
                                   media_group_id="test-group", message_id=ident)
        self.assertTrue(publishing.save_incoming(message(1), owner)["created"])
        self.assertFalse(publishing.save_incoming(message(1), owner)["created"])
        for ident in range(2, 11):
            publishing.save_incoming(message(ident), owner)
        with self.assertRaises(ValueError):
            publishing.save_incoming(message(11), owner)
        draft = publishing.draft_list(owner)["items"][0]
        self.assertEqual(len(draft["media"]), 10)
        self.assertTrue(draft["invalid_reason"])
        with self.assertRaises(ValueError):
            publishing.publish({"id": draft["id"], "title": "相册", "body": "",
                                "channels": ["navigation"]}, owner)

    def test_registered_channels_choices_and_revoked_permission(self):
        owner = 7654
        chat_id = -1001234567890
        key = f"tg_{abs(chat_id)}"
        publishing.register_channel(chat_id, str(chat_id), None, True, needs_details=True)
        self.assertNotIn(key, [item["key"] for item in publishing.draft_list(owner)["channels"]])
        publishing.register_channel(chat_id, "测试频道", None, True)
        post_id = publishing.create_draft(owner)["id"]
        publishing.save_draft({"id": post_id, "title": "标题", "body": "正文"}, owner)
        self.assertIn(key, [item["key"] for item in publishing.draft_list(owner)["channels"]])
        self.assertEqual(publishing.bot_choice(owner, post_id, toggle=key)["selected"], [key])
        data = {"id": post_id, "title": "标题", "body": "正文", "channels": [key]}
        preview = publishing.preview_publish(data, owner)
        self.assertEqual(preview["media_ids"], [])
        publishing.register_channel(chat_id, "测试频道", None, False)
        self.assertNotIn(key, [item["key"] for item in publishing.draft_list(owner)["channels"]])
        with self.assertRaisesRegex(ValueError, "权限"):
            publishing.publish({**data, "expected_media_ids": []}, owner)
        with self.assertRaises(ValueError):
            publishing.bot_choice(owner + 1, post_id)

    def test_shared_choice_rejects_stale_save_and_confirm(self):
        owner = 7661
        post_id = publishing.create_draft(owner)["id"]
        initial = {"id": post_id, "title": "标题", "body": "正文", "channels": ["navigation"],
                   "expected_channels": [], "expected_draft": {"title": "", "body": ""}}
        publishing.save_draft(initial, owner)
        draft = next(item for item in publishing.draft_list(owner)["items"] if item["id"] == post_id)
        self.assertEqual(draft["selected_channels"], ["navigation"])
        publishing.bot_choice(owner, post_id, toggle="navigation")
        with self.assertRaisesRegex(ValueError, "频道选择"):
            publishing.save_draft({**initial, "title": "不能覆盖", "expected_channels": ["navigation"],
                                   "expected_draft": {"title": "标题", "body": "正文"}}, owner)
        self.assertEqual(publishing.bot_draft(owner, post_id)["title"], "标题")
        data = {"id": post_id, "title": "标题", "body": "正文", "channels": ["navigation"],
                "expected_selection": ["navigation"], "expected_draft": {"title": "标题", "body": "正文"}}
        with self.assertRaisesRegex(ValueError, "频道选择"):
            publishing.preview_publish(data, owner)
        with self.assertRaisesRegex(ValueError, "频道选择"):
            publishing.publish({**data, "expected_media_ids": []}, owner)
        self.assertEqual(publishing.bot_choice(owner, post_id)["selected"], [])
        publishing.update_bot_text(owner, post_id, "title", "机器人修改")
        with self.assertRaisesRegex(ValueError, "草稿文字"):
            publishing.save_draft({**initial, "channels": [], "expected_channels": [],
                                   "expected_draft": {"title": "标题", "body": "正文"}}, owner)

    def test_draft_photo_is_private_and_queued_on_demand(self):
        owner = 7662
        message = SimpleNamespace(photo=[SimpleNamespace(file_id="photo-id")], video=None,
                                  caption="标题", text=None, media_group_id=None, message_id=988)
        post_id = publishing.save_incoming(message, owner)["id"]
        media_id = next(item for item in publishing.draft_list(owner)["items"] if item["id"] == post_id)["media"][0]["id"]
        self.assertIsNone(publishing.pending_photo())
        with self.assertRaisesRegex(ValueError, "无权"):
            publishing.draft_photo(post_id, media_id, owner + 1)
        self.assertIsNone(publishing.pending_photo())
        self.assertIsNone(publishing.draft_photo(post_id, media_id, owner))
        self.assertEqual(publishing.pending_photo()["id"], media_id)
        path = publishing.storage_dir() / f"{media_id}.preview.jpg"
        path.write_bytes(b"image")
        publishing.finish_photo(media_id)
        self.assertEqual(publishing.draft_photo(post_id, media_id, owner), path)

    def test_bot_preview_cannot_publish_after_selection_changes_back(self):
        owner = 7663
        post_id = publishing.create_draft(owner)["id"]
        publishing.save_draft({"id": post_id, "title": "标题", "body": ""}, owner)
        publishing.bot_choice(owner, post_id, toggle="navigation")
        preview = {"id": post_id, "title": "标题", "body": "", "channels": ["navigation"],
                   "expected_selection": ["navigation"], "expected_preview_nonce": "nonce", "nonce": "nonce"}
        publishing.bot_choice(owner, post_id, preview=preview)
        publishing.bot_choice(owner, post_id, toggle="navigation")
        publishing.bot_choice(owner, post_id, toggle="navigation")
        with self.assertRaisesRegex(ValueError, "预览"):
            publishing.publish(preview, owner)

    def test_status_returns_every_channel_for_recent_posts(self):
        owner = 7664
        post_id = publishing.create_draft(owner)["id"]
        conn = publishing.get_conn()
        try:
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO channel_publish_jobs
                    (post_id,channel_key,state,updated_at) VALUES(%s,%s,'pending',UTC_TIMESTAMP(6))""",
                                [(post_id, f"tg_{1000000000000 + index}") for index in range(110)])
            conn.commit()
        finally:
            conn.close()
        jobs = publishing.admin_jobs(owner)["items"]
        self.assertEqual(len(jobs), 110)
        self.assertTrue(all(job["state"] == "pending" for job in jobs))

    def test_unified_destinations_are_atomic_and_idempotent(self):
        image = io.BytesIO()
        Image.new("RGB", (4, 4)).save(image, format="PNG")
        for owner, to_channels, to_recommendation in ((7701, False, True), (7702, True, True), (7703, True, False)):
            with self.subTest(to_channels=to_channels, to_recommendation=to_recommendation):
                post_id = publishing.create_draft(owner)["id"]
                media = publishing.add_upload(post_id, owner, image.getvalue(), "image.png")
                channels = ["navigation"] if to_channels else []
                publishing.save_draft({"id": post_id, "title": "标题", "body": "真实适用条件",
                                       "channels": channels, "expected_channels": [],
                                       "expected_draft": {"title": "", "body": ""}}, owner)
                data = {"id": post_id, "title": "标题", "body": "真实适用条件",
                        "channels": channels, "expected_selection": channels,
                        "expected_draft": {"title": "标题", "body": "真实适用条件"},
                        "to_channels": to_channels, "to_recommendation": to_recommendation,
                        "recommendation": {"media_id": media["id"], "kind": "activity",
                                           "starts_at": "2020-01-01T00:00:00Z",
                                           "ends_at": "2099-01-01T00:00:00Z"} if to_recommendation else None}
                preview = publishing.preview_unified(data, owner)
                confirmed = {**data, "expected_media_ids": preview["media_ids"], "confirmed": True}
                with self.assertRaisesRegex(ValueError, "媒体"):
                    publishing.publish_unified({**confirmed, "expected_media_ids": []}, owner)
                self.assertEqual(publishing.bot_draft(owner, post_id)["title"], "标题")
                publishing.publish_unified(confirmed, owner)
                self.assertTrue(publishing.publish_unified(confirmed, owner)["replayed"])
                with self.assertRaisesRegex(ValueError, "已发布或内容已变化"):
                    publishing.publish_unified({**confirmed, "body": "修改"}, owner)
                self.assertEqual(bool(publishing.public_catalog(post_id)), to_channels)
                self.assertEqual(bool(publishing.admin_jobs(owner)["items"]), to_channels)
                self.assertEqual(bool(recommendations.media(post_id, admin=True)), to_recommendation)
                with self.assertRaises(ValueError):
                    publishing.publish_unified(confirmed, owner + 1)

    def test_recommendation_failure_rolls_back_both_destinations(self):
        owner = 7704
        post_id = publishing.create_draft(owner)["id"]
        image = io.BytesIO()
        Image.new("RGB", (4, 4)).save(image, format="PNG")
        media = publishing.add_upload(post_id, owner, image.getvalue(), "image.png")
        publishing.bot_choice(owner, post_id, toggle="navigation")
        publishing.save_draft({"id": post_id, "title": "标题", "body": "适用条件"}, owner)
        data = {"id": post_id, "title": "标题", "body": "适用条件", "channels": ["navigation"],
                "expected_selection": ["navigation"], "expected_draft": {"title": "标题", "body": "适用条件"},
                "to_channels": True, "to_recommendation": True, "expected_media_ids": [media["id"]], "confirmed": True,
                "recommendation": {"media_id": media["id"], "kind": "activity",
                                   "starts_at": "2020-01-01T00:00:00Z", "ends_at": "2099-01-01T00:00:00Z"}}
        with patch.object(recommendations, "save_prepared", side_effect=ValueError("推荐失败")):
            with self.assertRaisesRegex(ValueError, "推荐失败"):
                publishing.publish_unified(data, owner)
        self.assertEqual(publishing.admin_jobs(owner)["items"], [])
        self.assertIsNone(recommendations.media(post_id, admin=True))
        self.assertEqual(publishing.bot_draft(owner, post_id)["title"], "标题")

    def test_unified_replays_if_another_request_finishes_during_preparation(self):
        owner = 7706
        post_id = publishing.create_draft(owner)["id"]
        image = io.BytesIO()
        Image.new("RGB", (4, 4)).save(image, format="PNG")
        media = publishing.add_upload(post_id, owner, image.getvalue(), "image.png")
        publishing.save_draft({"id": post_id, "title": "标题", "body": "适用条件"}, owner)
        data = {"id": post_id, "title": "标题", "body": "适用条件", "channels": [],
                "expected_selection": [], "expected_draft": {"title": "标题", "body": "适用条件"},
                "to_channels": False, "to_recommendation": True, "expected_media_ids": [media["id"]], "confirmed": True,
                "recommendation": {"media_id": media["id"], "kind": "activity",
                                   "starts_at": "2020-01-01T00:00:00Z", "ends_at": "2099-01-01T00:00:00Z"}}
        prepare = publishing._prepare_unified_recommendation

        def finish_first(payload, actor):
            prepared = prepare(payload, actor)
            with patch.object(publishing, "_prepare_unified_recommendation", return_value=prepared):
                publishing.publish_unified(data, owner)
            return prepare(payload, actor)

        with patch.object(publishing, "_prepare_unified_recommendation", side_effect=finish_first):
            self.assertTrue(publishing.publish_unified(data, owner)["replayed"])
        self.assertIsNotNone(recommendations.media(post_id, admin=True))

    def test_forwarded_video_is_only_queued_on_owner_request(self):
        owner = 7705
        message = SimpleNamespace(photo=None, video=SimpleNamespace(file_id="video-id"),
                                  caption="标题", text=None, media_group_id=None, message_id=989)
        post_id = publishing.save_incoming(message, owner)["id"]
        media_id = next(item for item in publishing.draft_list(owner)["items"] if item["id"] == post_id)["media"][0]["id"]
        self.assertIsNone(publishing.pending_recommendation_video())
        with self.assertRaises(ValueError):
            publishing.recommendation_media(post_id, media_id, owner + 1)
        self.assertIsNone(publishing.pending_recommendation_video())
        self.assertEqual(publishing.recommendation_media(post_id, media_id, owner)["state"], "queued")
        item = publishing.pending_recommendation_video()
        self.assertEqual(item["id"], media_id)
        with patch.object(publishing, "read_setting", return_value="0"), \
                patch.object(publishing, "write_setting"), \
                patch.object(worker, "download_media", return_value=b"\x00\x00\x00\x18ftypisom"):
            worker.recommendation_video_turn(MagicMock())
        self.assertEqual(publishing.recommendation_media(post_id, media_id, owner)["state"], "ready")

    def test_robot_selection_preview_and_confirm_uses_shared_queue(self):
        owner = 7655
        post_id = publishing.create_draft(owner)["id"]
        publishing.save_draft({"id": post_id, "title": "标题", "body": "正文"}, owner)
        bot = MagicMock()
        call = SimpleNamespace(id="1", from_user=SimpleNamespace(id=owner),
                               message=SimpleNamespace(chat=SimpleNamespace(type="private", id=owner), message_id=1),
                               data=f"t:{post_id}:navigation:0")
        with patch.object(worker, "admin_ids", return_value={owner}):
            worker.handle_callback(bot, call)
            self.assertEqual(publishing.bot_choice(owner, post_id)["selected"], ["navigation"])
            call.data = f"v:{post_id}"
            worker.handle_callback(bot, call)
            preview = publishing.bot_choice(owner, post_id)["preview"]
            self.assertEqual(preview["expected_media_ids"], [])
            publishing.update_bot_text(owner, post_id, "title", "修改后的标题")
            call.data = f"f:{post_id}:{preview['nonce']}"
            worker.handle_callback(bot, call)
            self.assertEqual(publishing.bot_draft(owner, post_id)["title"], "修改后的标题")
            call.data = f"v:{post_id}"
            worker.handle_callback(bot, call)
            preview = publishing.bot_choice(owner, post_id)["preview"]
            call.data = f"f:{post_id}:{preview['nonce']}"
            worker.handle_callback(bot, call)
            worker.handle_callback(bot, call)
        jobs = publishing.admin_jobs(owner)["items"]
        self.assertEqual([(job["channel_key"], job["state"]) for job in jobs], [("navigation", "pending")])
        self.assertEqual(publishing.public_catalog(post_id)["title"], "修改后的标题")


if __name__ == "__main__":
    unittest.main()
