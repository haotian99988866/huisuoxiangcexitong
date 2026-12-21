from datetime import datetime
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

import venue_hub_sync as hub


VENUE_ID = 99


class FakeBot:
    def __init__(self):
        self.sent = []
        self.deleted = []
        self._next = 200

    def _message(self):
        self._next += 1
        return SimpleNamespace(message_id=self._next)

    def send_message(self, chat_id, text, **kwargs):
        message = self._message()
        self.sent.append(("text", chat_id, text, kwargs, message.message_id))
        return message

    def send_photo(self, chat_id, file_id, **kwargs):
        message = self._message()
        self.sent.append(("photo", chat_id, file_id, kwargs, message.message_id))
        return message

    def send_video(self, chat_id, file_id, **kwargs):
        message = self._message()
        self.sent.append(("video", chat_id, file_id, kwargs, message.message_id))
        return message

    def send_media_group(self, chat_id, album, **kwargs):
        messages = []
        for item in album:
            message = self._message()
            self.sent.append(("album", chat_id, item.media, kwargs, message.message_id))
            messages.append(message)
        return messages

    def edit_message_reply_markup(self, chat_id, message_id, **kwargs):
        self.sent.append(("markup", chat_id, message_id, kwargs, message_id))
        return SimpleNamespace(message_id=message_id)

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


def snapshot(**overrides):
    data = {
        "venue_id": VENUE_ID,
        "venue_name": "测试会所",
        "shift_start": datetime(2026, 12, 21, 6, 0, 0),
        "shift_end": datetime(2026, 12, 21, 18, 0, 0),
        "shift_name": "白班",
        "codes": ["012", "015"],
        "sections": [
            {
                "title": "中式按摩",
                "detail": "",
                "items": ["肩颈｜20美元｜60分钟"],
                "codes": ["012", "015"],
            }
        ],
        "photos": [
            {"code": "012", "file_id": "photo-a", "media_type": "photo"},
            {"code": "012", "file_id": "photo-b", "media_type": "photo"},
            {"code": "015", "file_id": "photo-c", "media_type": "photo"},
        ],
    }
    data.update(overrides)
    return data


class VenueHubSyncTests(unittest.TestCase):
    def setUp(self):
        hub.ensure_tables()
        self.footer_backup = hub._load_post(hub.FOOTER_VENUE_ID)
        self.hub_patch = patch.object(hub, "hub_venue_ids", lambda: (VENUE_ID,))
        self.hub_patch.start()
        self.addCleanup(self.hub_patch.stop)
        self.candidate_patch = patch.object(hub, "HUB_CANDIDATE_IDS", (VENUE_ID, 5))
        self.candidate_patch.start()
        self.addCleanup(self.candidate_patch.stop)
        self.name_patch = patch.dict(hub.VENUE_NAMES, {VENUE_ID: "测试会所", 5: "大西洋/五象会所"})
        self.name_patch.start()
        self.addCleanup(self.name_patch.stop)
        self.gap_patch = patch.object(hub, "SEND_GAP_SECONDS", 0)
        self.gap_patch.start()
        self.addCleanup(self.gap_patch.stop)

    def tearDown(self):
        conn = hub.get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM venue_hub_posts WHERE venue_id IN (%s, %s)",
                    (VENUE_ID, 5),
                )
            conn.commit()
        finally:
            conn.close()
        if self.footer_backup:
            hub._save_post(
                hub.FOOTER_VENUE_ID,
                self.footer_backup["shift_start"],
                self.footer_backup["shift_name"],
                self.footer_backup["message_ids"],
                self.footer_backup["content_hash"],
            )
        else:
            hub._delete_post(hub.FOOTER_VENUE_ID)

    def test_header_shows_service_price_and_duration(self):
        text = hub.header_text(snapshot())
        self.assertTrue(text.startswith(hub.HUB_MARKER))
        self.assertIn("测试会所 · 白班 · 2026-12-21", text)
        self.assertIn("肩颈｜20美元｜60分钟", text)
        self.assertIn("012  015", text)
        self.assertNotIn("https://t.me/", text)
        self.assertNotIn("小程序", text)

    def test_mingxi_header_includes_half_price(self):
        text = hub.header_text(snapshot(sections=[{
            "title": "8号牌",
            "detail": "半价$239 · 45分钟  会员$479 · 90分钟",
            "items": [],
            "codes": ["839"],
        }], codes=["839"]))
        self.assertIn("半价$239 · 45分钟", text)
        self.assertIn("会员$479 · 90分钟", text)

    def test_replaces_previous_block_after_success(self):
        bot = FakeBot()
        with patch.object(hub, "load_snapshot", return_value=snapshot()):
            first = hub.publish_venue(bot, VENUE_ID)
        self.assertTrue(first)
        self.assertEqual(bot.sent[0][0], "photo")
        photos = [item for item in bot.sent if item[0] == "photo"]
        self.assertEqual(len(photos), 3)
        footer = [item for item in bot.sent if item[0] == "text"]
        self.assertEqual(len(footer), 1)
        self.assertEqual(footer[0][2], hub.footer_text())
        footer_buttons = footer[0][3]["reply_markup"].to_dict()["inline_keyboard"][0]
        self.assertEqual(footer_buttons[0]["text"], "测试会所")
        self.assertEqual(footer_buttons[0]["url"], f"{hub.HUB_CHANNEL_URL}/{photos[0][4]}")
        self.assertFalse(any(item[0] == "album" for item in bot.sent))
        self.assertIn("测试会所 012", photos[0][3]["caption"])
        self.assertIn("肩颈｜20美元｜60分钟", photos[0][3]["caption"])
        self.assertIn("2026年12月21日白班出勤", photos[0][3]["caption"])
        markup = photos[0][3]["reply_markup"].to_dict()["inline_keyboard"][0]
        self.assertEqual([button["text"] for button in markup], ["小程序查看", "联系昊天"])
        self.assertEqual(markup[0]["url"], "https://t.me/haotianzhaopian_bot?startapp=venue")
        self.assertTrue(markup[1]["url"].startswith("https://t.me/haotian99988866?text="))
        self.assertIn("%E9%A2%84%E7%BA%A6%E5%B7%A5%E5%8F%B7012", markup[1]["url"])
        edited = [item for item in bot.sent if item[0] == "markup"]
        self.assertEqual(len(edited), 3)
        edited_url = edited[0][3]["reply_markup"].to_dict()["inline_keyboard"][0][1]["url"]
        self.assertIn(f"{hub.HUB_CHANNEL_URL}/{photos[0][4]}", edited_url.replace("%3A", ":").replace("%2F", "/"))

        updated = snapshot(codes=["012", "018"], photos=[
            {"code": "018", "file_id": "photo-d", "media_type": "photo"},
        ], sections=[{
            "title": "中式按摩",
            "detail": "",
            "items": ["肩颈｜20美元｜60分钟"],
            "codes": ["012", "018"],
        }])
        with patch.object(hub, "load_snapshot", return_value=updated):
            second = hub.publish_venue(bot, VENUE_ID)
        self.assertIn((hub.HUB_CHANNEL_ID, first[0]), bot.deleted)
        self.assertEqual(hub._load_post(VENUE_ID)["message_ids"], second)
        latest_footer = [item for item in bot.sent if item[0] == "text"][-1]
        latest_buttons = latest_footer[3]["reply_markup"].to_dict()["inline_keyboard"][0]
        self.assertEqual(latest_buttons[0]["url"], f"{hub.HUB_CHANNEL_URL}/{second[0]}")
        self.assertIn((hub.HUB_CHANNEL_ID, footer[0][4]), bot.deleted)

    def test_send_failure_keeps_old_block(self):
        bot = FakeBot()
        with patch.object(hub, "load_snapshot", return_value=snapshot()):
            first = hub.publish_venue(bot, VENUE_ID)

        def boom(*_args, **_kwargs):
            raise RuntimeError("send failed")

        bot.send_photo = boom
        updated = snapshot(codes=["012"])
        with patch.object(hub, "load_snapshot", return_value=updated):
            self.assertIsNone(hub.publish_venue(bot, VENUE_ID))
        self.assertEqual(hub._load_post(VENUE_ID)["message_ids"], first)

    def test_unchanged_snapshot_skips_resend(self):
        bot = FakeBot()
        with patch.object(hub, "load_snapshot", return_value=snapshot()):
            first = hub.publish_venue(bot, VENUE_ID)
            second = hub.publish_venue(bot, VENUE_ID)
        self.assertEqual(first, second)
        photos = [item for item in bot.sent if item[0] == "photo"]
        self.assertEqual(len(photos), 3)
        footers = [item for item in bot.sent if item[0] == "text"]
        self.assertEqual(len(footers), 1)

    def test_paused_venue_is_removed(self):
        bot = FakeBot()
        hub._save_post(5, datetime(2026, 12, 21, 6, 0, 0), "白班", [333], "old")
        self.assertIsNone(hub.publish_venue(bot, 5))
        self.assertEqual(bot.deleted, [(hub.HUB_CHANNEL_ID, 333)])
        self.assertIsNone(hub._load_post(5))
        self.assertFalse(any(item[0] == "text" for item in bot.sent))

    def test_schedule_does_not_publish_attendance(self):
        bot = FakeBot()
        with patch.object(hub, "publish_venue") as publish:
            hub.schedule_venue(bot, VENUE_ID, delay=0.2)
            time.sleep(0.4)
        publish.assert_not_called()
        self.assertEqual(bot.sent, [])

    def test_schedule_all_clears_recorded_footer(self):
        bot = FakeBot()
        hub._save_post(hub.FOOTER_VENUE_ID, datetime(2026, 12, 21, 6, 0, 0), "白班", [901], "footer")
        with patch.object(hub, "publish_venue") as publish:
            hub.schedule_all(bot, delay=0.2)
            time.sleep(0.5)
        publish.assert_not_called()
        self.assertEqual(bot.sent, [])
        self.assertEqual(bot.deleted, [(hub.HUB_CHANNEL_ID, 901)])
        self.assertIsNone(hub._load_post(hub.FOOTER_VENUE_ID))

    def test_massage_sends_one_photo_per_technician_with_services(self):
        bot = FakeBot()
        massage = snapshot(
            venue_id=1,
            venue_name="名玺水汇按摩",
            sections=[
                {
                    "title": "⭐️ 中项",
                    "service_name": "柔式风情按摩",
                    "price": "129",
                    "duration": "80分钟",
                    "detail": "129美元｜80分钟",
                    "items": ["柔式风情按摩｜129美元｜80分钟"],
                    "codes": ["012", "015", "018"],
                },
                {
                    "title": "🌸 修脚师",
                    "service_name": "专业修脚",
                    "price": "29",
                    "duration": "面议",
                    "detail": "29美元｜面议",
                    "items": ["专业修脚｜29美元｜面议"],
                    "codes": ["015"],
                },
            ],
            codes=["012", "015", "018"],
        )
        with patch.object(hub, "PRICE_MEDIA_VENUE_IDS", frozenset({VENUE_ID})):
            with patch.object(hub, "load_snapshot", return_value=massage):
                hub.publish_venue(bot, VENUE_ID)
        photos = [item for item in bot.sent if item[0] == "photo"]
        self.assertEqual(len(photos), 2)
        self.assertFalse(any(item[0] == "album" for item in bot.sent))
        self.assertNotIn("018", "".join(item[3].get("caption", "") for item in photos))
        caption = photos[0][3]["caption"]
        self.assertEqual(caption.splitlines()[0], "名玺水汇按摩 012")
        self.assertIn("柔式风情按摩｜129美元｜80分钟", caption)
        self.assertIn("2026年12月21日白班出勤", caption)
        self.assertEqual(caption.splitlines()[-1], "#名玺按摩 #西港会所 #名玺昊天")
        self.assertIn("专业修脚｜29美元｜面议", photos[1][3]["caption"])
        markup = photos[0][3]["reply_markup"].to_dict()["inline_keyboard"][0]
        self.assertEqual([button["text"] for button in markup], ["小程序查看", "联系昊天"])
        self.assertTrue(markup[1]["url"].startswith("https://t.me/haotian99988866?text="))

    def test_massage_code_padding_merges_photo_and_services(self):
        codes, photos, sections = hub._normalize_massage_codes(
            ["26", "026"],
            [{"code": "026", "file_id": "photo-26", "media_type": "photo"}],
            [{"title": "高项", "codes": ["26"]}],
        )
        self.assertEqual(codes, ["026"])
        self.assertEqual(photos[0]["code"], "026")
        self.assertEqual(sections[0]["codes"], ["026"])

    def test_footer_links_to_each_venue_first_photo(self):
        bot = FakeBot()
        hub._save_post(VENUE_ID, datetime(2026, 12, 21, 6, 0, 0), "白班", [501, 502], "hash-a")
        hub.refresh_footer(bot)
        footer = [item for item in bot.sent if item[0] == "text"][-1]
        buttons = footer[3]["reply_markup"].to_dict()["inline_keyboard"][0]
        self.assertEqual(buttons[0]["url"], f"{hub.HUB_CHANNEL_URL}/501")
        hub.refresh_footer(bot)
        self.assertEqual(len([item for item in bot.sent if item[0] == "text"]), 1)
        hub.refresh_footer(bot, force=True)
        self.assertEqual(len([item for item in bot.sent if item[0] == "text"]), 2)
        self.assertIn((hub.HUB_CHANNEL_ID, footer[4]), bot.deleted)

    def test_ktv_is_ignored(self):
        bot = FakeBot()
        self.assertIsNone(hub.publish_venue(bot, 3))
        hub.schedule_venue(bot, 3, delay=0.1)
        time.sleep(0.3)
        self.assertEqual(bot.sent, [])


if __name__ == "__main__":
    unittest.main()
