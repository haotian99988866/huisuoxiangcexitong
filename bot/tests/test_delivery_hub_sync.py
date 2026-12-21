from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import delivery_hub_sync as hub
from link_registry import url as link_url


VENUE_ID = 99


class FakeBot:
    def __init__(self):
        self.sent = []
        self.deleted = []
        self._next = 400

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
            self.sent.append(("album", chat_id, item.media, kwargs, message.message_id, getattr(item, "caption", None)))
            messages.append(message)
        return messages

    def edit_message_reply_markup(self, chat_id, message_id, **kwargs):
        self.sent.append(("markup", chat_id, message_id, kwargs, message_id))
        return SimpleNamespace(message_id=message_id)

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    def copy_message(self, chat_id, from_chat_id, message_id, **kwargs):
        message = self._message()
        self.sent.append(("copy", chat_id, from_chat_id, message_id, kwargs, message.message_id))
        return message

    def copy_messages(self, chat_id, from_chat_id, message_ids, **kwargs):
        messages = []
        for source_id in message_ids:
            message = self._message()
            self.sent.append(("copy_album", chat_id, from_chat_id, source_id, kwargs, message.message_id))
            messages.append(message)
        return messages

    def pin_chat_message(self, chat_id, message_id, **kwargs):
        self.sent.append(("pin", chat_id, message_id, kwargs, message_id))

    def unpin_chat_message(self, chat_id, message_id=None, **kwargs):
        self.sent.append(("unpin", chat_id, message_id, kwargs, message_id))


def snapshot(**overrides):
    data = {
        "venue_id": VENUE_ID,
        "venue_name": "西港160💲外送",
        "shift_start": datetime(2026, 12, 21, 6, 0, 0),
        "shift_end": datetime(2026, 12, 21, 18, 0, 0),
        "shift_name": "白班",
        "price_text": "$160 · 90分钟",
        "codes": ["档案12", "S39"],
        "photos": [
            {"code": "档案12", "file_id": "photo-a", "media_type": "photo"},
            {"code": "S39", "file_id": "photo-b", "media_type": "photo"},
        ],
    }
    data.update(overrides)
    return data


class DeliveryHubSyncTests(unittest.TestCase):
    def setUp(self):
        hub.ensure_tables()
        self.footer_backup = hub._load_post(hub.FOOTER_VENUE_ID)
        self.automation_patch = patch.object(hub, "HUB_AUTOMATION_ENABLED", True)
        self.automation_patch.start()
        self.addCleanup(self.automation_patch.stop)
        self.ids_patch = patch.object(hub, "HUB_VENUE_IDS", (VENUE_ID,))
        self.ids_patch.start()
        self.addCleanup(self.ids_patch.stop)
        self.button_patch = patch.dict(hub.HUB_VENUE_BUTTONS, {VENUE_ID: "160"})
        self.button_patch.start()
        self.addCleanup(self.button_patch.stop)
        self.link_patch = patch.dict(hub.HUB_VENUE_LINK_KEYS, {VENUE_ID: "delivery.160"})
        self.link_patch.start()
        self.addCleanup(self.link_patch.stop)
        self.gap_patch = patch.object(hub, "SEND_GAP_SECONDS", 0)
        self.gap_patch.start()
        self.addCleanup(self.gap_patch.stop)

    def tearDown(self):
        conn = hub.get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM delivery_hub_posts WHERE venue_id = %s",
                    (VENUE_ID,),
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

    def test_caption_uses_channel_price(self):
        text = hub.media_caption(snapshot(), "档案12")
        self.assertEqual(text.splitlines()[0], "西港160💲外送 档案12")
        self.assertEqual(text.splitlines()[1], "$160 · 90分钟")
        self.assertEqual(text.splitlines()[2], "2026年12月21日白班出勤")

    def test_caption_keeps_source_text_and_system_lines(self):
        text = hub.media_caption(snapshot(), "档案12", "原说明")
        self.assertEqual(text.splitlines()[0], "原说明")
        self.assertEqual(text.splitlines()[2], "西港160💲外送 档案12")
        self.assertIn("$160", text)

    def test_sanitize_source_caption_strips_contacts(self):
        text = hub.sanitize_source_caption("介绍 https://t.me/example @someone 0123456789")
        self.assertEqual(text, "介绍")

    def test_captioned_album_becomes_one_unit(self):
        created = datetime(2026, 12, 21, 10, 0, 0)
        items = [
            {
                "person_id": 12,
                "code": "档案12",
                "file_id": f"photo-{index}",
                "media_type": "photo",
                "media_group_id": "g1",
                "caption": "原说明" if index == 3 else "",
                "created_at": created,
                "id": index,
            }
            for index in range(1, 4)
        ]
        units = hub.build_publish_units(items, {"g1": "原说明"})
        self.assertEqual(len(units), 1)
        self.assertEqual(units[0]["kind"], "album")
        self.assertEqual(units[0]["code"], "档案12")
        self.assertEqual(units[0]["source_caption"], "原说明")
        self.assertEqual([item["file_id"] for item in units[0]["items"]], ["photo-1", "photo-2", "photo-3"])

    def test_uncaptioned_group_stays_separate_people(self):
        created = datetime(2026, 12, 21, 10, 0, 0)
        items = [
            {
                "person_id": 21,
                "code": "档案21",
                "file_id": "photo-a",
                "media_type": "photo",
                "media_group_id": "g2",
                "caption": "",
                "created_at": created,
                "id": 1,
            },
            {
                "person_id": 22,
                "code": "档案22",
                "file_id": "photo-b",
                "media_type": "photo",
                "media_group_id": "g2",
                "caption": "",
                "created_at": created,
                "id": 2,
            },
        ]
        units = hub.build_publish_units(items, {})
        self.assertEqual([unit["kind"] for unit in units], ["single", "single"])
        self.assertEqual([unit["code"] for unit in units], ["档案21", "档案22"])

    def test_publish_sends_photos_and_footer(self):
        bot = FakeBot()
        with patch.object(hub, "load_snapshot", return_value=snapshot()):
            first = hub.publish_venue(bot, VENUE_ID)
        photos = [item for item in bot.sent if item[0] == "photo"]
        footer = [item for item in bot.sent if item[0] == "text"]
        self.assertEqual(len(photos), 2)
        self.assertEqual(len(footer), 1)
        self.assertEqual(footer[0][2], hub.footer_text())
        rows = footer[0][3]["reply_markup"].to_dict()["inline_keyboard"]
        buttons = rows[0]
        self.assertEqual(buttons[0]["text"], "160")
        self.assertEqual(buttons[0]["url"], link_url("delivery.160"))
        self.assertEqual([[button["text"] for button in row] for row in rows[1:]], [
            ["推荐服务", "昊天西港信息服务"],
            ["吉隆坡外送", "西港会所", "金边外送"],
            ["小程序", "返回导航", "联系昊天"],
        ])
        self.assertEqual([[button["style"] for button in row] for row in rows[1:]], [
            ["primary", "primary"],
            ["danger", "danger", "danger"],
            ["success", "primary", "success"],
        ])
        self.assertEqual(rows[2][0]["url"], link_url("activity"))
        self.assertEqual(rows[3][1]["url"], link_url("nav.home"))
        markup = photos[0][3]["reply_markup"].to_dict()["inline_keyboard"][0]
        self.assertEqual([button["text"] for button in markup], ["小程序查看", "联系昊天"])
        self.assertEqual(markup[0]["url"], "https://t.me/haotianzhaopian_bot?startapp=delivery")
        self.assertIn("$160", photos[0][3]["caption"])
        self.assertEqual(hub._load_post(VENUE_ID)["message_ids"], first)

        updated = snapshot(
            codes=["档案18"],
            photos=[{"code": "档案18", "file_id": "photo-c", "media_type": "photo"}],
        )
        with patch.object(hub, "load_snapshot", return_value=updated):
            second = hub.publish_venue(bot, VENUE_ID)
        self.assertIn((hub.HUB_CHANNEL_ID, first[0]), bot.deleted)
        latest_footer = [item for item in bot.sent if item[0] == "text"][-1]
        latest_buttons = latest_footer[3]["reply_markup"].to_dict()["inline_keyboard"][0]
        self.assertEqual(latest_buttons[0]["url"], link_url("delivery.160"))
        self.assertTrue(any(item[0] == "pin" for item in bot.sent))

    def test_captioned_album_sends_group_then_system_text(self):
        bot = FakeBot()
        album_snapshot = snapshot(
            codes=["档案1498"],
            photos=[
                {"code": "档案1498", "file_id": "photo-1", "media_type": "photo"},
                {"code": "档案1498", "file_id": "photo-2", "media_type": "photo"},
                {"code": "档案1498", "file_id": "photo-3", "media_type": "photo"},
            ],
            units=[{
                "kind": "album",
                "code": "档案1498",
                "source_caption": "原说明",
                "items": [
                    {"file_id": "photo-1", "media_type": "photo"},
                    {"file_id": "photo-2", "media_type": "photo"},
                    {"file_id": "photo-3", "media_type": "photo"},
                ],
            }],
        )
        with patch.object(hub, "load_snapshot", return_value=album_snapshot):
            message_ids = hub.publish_venue(bot, VENUE_ID)
        albums = [item for item in bot.sent if item[0] == "album"]
        texts = [item for item in bot.sent if item[0] == "text"]
        photos = [item for item in bot.sent if item[0] == "photo"]
        self.assertEqual(len(albums), 3)
        self.assertEqual(len(photos), 0)
        self.assertTrue(all(item[5] in (None, "") for item in albums))
        self.assertEqual(len(texts), 2)
        followup = texts[0]
        self.assertIn("原说明", followup[2])
        self.assertIn("档案1498", followup[2])
        self.assertIn("$160", followup[2])
        markup = followup[3]["reply_markup"].to_dict()["inline_keyboard"][0]
        self.assertEqual([button["text"] for button in markup], ["小程序查看", "联系昊天"])
        self.assertEqual(texts[1][2], hub.footer_text())
        self.assertEqual(hub._load_post(VENUE_ID)["message_ids"], message_ids)
        self.assertEqual(len(message_ids), 4)

    def test_unchanged_snapshot_skips_resend(self):
        bot = FakeBot()
        with patch.object(hub, "load_snapshot", return_value=snapshot()):
            first = hub.publish_venue(bot, VENUE_ID)
            second = hub.publish_venue(bot, VENUE_ID)
        self.assertEqual(first, second)
        self.assertEqual(len([item for item in bot.sent if item[0] == "photo"]), 2)
        self.assertEqual(len([item for item in bot.sent if item[0] == "text"]), 1)

    def test_empty_shift_clears_old_block(self):
        bot = FakeBot()
        hub._save_post(VENUE_ID, datetime(2026, 12, 21, 6, 0, 0), "白班", [501], "old")
        empty = snapshot(codes=[], photos=[])
        with patch.object(hub, "load_snapshot", return_value=empty):
            self.assertEqual(hub.publish_venue(bot, VENUE_ID), [])
        self.assertIn((hub.HUB_CHANNEL_ID, 501), bot.deleted)
        self.assertIsNone(hub._load_post(VENUE_ID))

    def test_other_venue_is_ignored(self):
        bot = FakeBot()
        self.assertIsNone(hub.publish_venue(bot, 1))
        self.assertEqual(bot.sent, [])


class DeliveryHubMirrorTests(unittest.TestCase):
    SOURCE_CHAT_ID = -1002433638615

    def setUp(self):
        hub.ensure_tables()
        self.footer_backup = hub._load_post(hub.FOOTER_VENUE_ID)
        self.automation_patch = patch.object(hub, "HUB_AUTOMATION_ENABLED", True)
        self.automation_patch.start()
        self.addCleanup(self.automation_patch.stop)
        self.gap_patch = patch.object(hub, "SEND_GAP_SECONDS", 0)
        self.gap_patch.start()
        self.addCleanup(self.gap_patch.stop)
        self._clear_jobs()

    def tearDown(self):
        self._clear_jobs()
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

    def _clear_jobs(self):
        conn = hub.get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM delivery_hub_mirrors WHERE source_chat_id = %s",
                    (self.SOURCE_CHAT_ID,),
                )
            conn.commit()
        finally:
            conn.close()

    def _message(self, message_id, content_type="photo", album=None, text=None, bot=False):
        return SimpleNamespace(
            chat=SimpleNamespace(id=self.SOURCE_CHAT_ID),
            message_id=message_id,
            content_type=content_type,
            media_group_id=album,
            text=text,
            caption=None,
            from_user=SimpleNamespace(is_bot=bot) if bot else None,
        )

    def test_new_source_post_is_copied_without_buttons_then_footer_is_pinned(self):
        bot = FakeBot()
        self.assertTrue(hub.enqueue_source_post(self._message(8801)))
        conn = hub.get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE delivery_hub_mirrors SET due_at=NOW()"
                    " WHERE source_chat_id=%s AND post_key=%s",
                    (self.SOURCE_CHAT_ID, "message:8801"),
                )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(hub.process_due_mirrors(bot), 1)
        copies = [item for item in bot.sent if item[0] == "copy"]
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0][1], hub.HUB_CHANNEL_ID)
        self.assertEqual(copies[0][2], self.SOURCE_CHAT_ID)
        self.assertEqual(copies[0][3], 8801)
        self.assertNotIn("reply_markup", copies[0][4])
        footer = [item for item in bot.sent if item[0] == "text"][-1]
        self.assertEqual(footer[2], hub.footer_text())
        self.assertEqual(bot.sent[-1][0], "pin")
        self.assertFalse(hub.enqueue_source_post(self._message(8801)))

    def test_album_is_copied_as_group(self):
        bot = FakeBot()
        self.assertTrue(hub.enqueue_source_post(self._message(8811, album="g-mirror")))
        self.assertTrue(hub.enqueue_source_post(self._message(8812, album="g-mirror")))
        conn = hub.get_conn()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE delivery_hub_mirrors SET due_at=NOW()"
                    " WHERE source_chat_id=%s AND post_key=%s",
                    (self.SOURCE_CHAT_ID, "album:g-mirror"),
                )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(hub.process_due_mirrors(bot), 1)
        copies = [item for item in bot.sent if item[0] == "copy_album"]
        self.assertEqual([item[3] for item in copies], [8811, 8812])
        self.assertTrue(all("reply_markup" not in item[4] for item in copies))

    def test_footer_text_uses_shift_date_and_name(self):
        self.assertEqual(
            hub.footer_text(datetime(2026, 12, 21, 16, 50)),
            "以上是西港2026年12月21日白班出勤妹妹所有信息，如有喜欢的妹妹私我了解详情，获取更多优惠",
        )
        self.assertEqual(
            hub.footer_text(datetime(2026, 12, 21, 18, 0)),
            "以上是西港2026年12月21日晚班出勤妹妹所有信息，如有喜欢的妹妹私我了解详情，获取更多优惠",
        )
        self.assertEqual(
            hub.footer_text(datetime(2026, 12, 22, 1, 0)),
            "以上是西港2026年12月21日晚班出勤妹妹所有信息，如有喜欢的妹妹私我了解详情，获取更多优惠",
        )
        self.assertNotEqual(
            hub.footer_hash(text=hub.footer_text(datetime(2026, 12, 21, 16, 50))),
            hub.footer_hash(text=hub.footer_text(datetime(2026, 12, 21, 18, 0))),
        )

    def test_source_footer_and_bot_posts_are_not_mirrored(self):
        self.assertFalse(hub.enqueue_source_post(self._message(
            8821, content_type="text",
            text="📍 本频道每日更新：今日出勤名单 · 技师照片 · 价格",
        )))
        self.assertFalse(hub.enqueue_source_post(self._message(8822, bot=True)))
        self.assertFalse(hub.enqueue_source_post(SimpleNamespace(
            chat=SimpleNamespace(id=hub.HUB_CHANNEL_ID),
            message_id=1,
            content_type="photo",
            media_group_id=None,
            text=None,
            caption=None,
            from_user=None,
        )))

    def test_disabled_automation_skips_mirror_and_clears_footer(self):
        bot = FakeBot()
        hub.HUB_AUTOMATION_ENABLED = False
        self.assertFalse(hub.enqueue_source_post(self._message(8901)))
        hub._save_post(
            hub.FOOTER_VENUE_ID,
            datetime(2026, 12, 21, 6, 0, 0),
            "白班",
            [901],
            "footer",
        )
        with patch.object(hub, "STARTUP_DELAY_SECONDS", 0):
            hub.schedule_all(bot, delay=0.05)
            import time
            time.sleep(0.2)
        self.assertIn((hub.HUB_CHANNEL_ID, 901), bot.deleted)
        self.assertIsNone(hub._load_post(hub.FOOTER_VENUE_ID))
        self.assertEqual(hub.process_due_mirrors(bot), 0)


if __name__ == "__main__":
    unittest.main()
