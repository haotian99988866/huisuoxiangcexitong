from types import SimpleNamespace
import json
import unittest
from unittest.mock import Mock, patch
import uuid

import pymysql
from telebot import apihelper

from config.channels import LISTEN_CHANNELS
from db import get_conn
import link_registry
import post_navigation as navigation


def message(ident=1, chat=navigation.CHANNEL_ID, user=None, album=None):
    return SimpleNamespace(chat=SimpleNamespace(id=chat), message_id=ident,
                           content_type="photo", from_user=user, media_group_id=album,
                           text=None, caption=None)


def without_check(test, rows):
    test.assertEqual(rows[-1][0]["text"], "查车 / 查证件")
    test.assertEqual(rows[-1][0]["url"], "https://t.me/haotianxp999888666")
    test.assertEqual(len(rows[-1]), 1)
    return rows[:-1]


class NavigationTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(link_registry, "snapshot", return_value=link_registry.seed_map())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_main_keyboard_uses_compact_category_entries(self):
        rows = navigation.keyboard().to_dict()["inline_keyboard"]
        self.assertEqual(sum(len(row) for row in rows), 8)
        self.assertEqual([len(row) for row in rows], [2, 3, 1, 2])
        self.assertEqual([button["text"] for button in rows[0]], ["活动", "服务反馈"])
        self.assertEqual([button["text"] for button in rows[1]], ["西港外送", "福利专区", "西港会所"])
        self.assertEqual([button["text"] for button in rows[2]], ["东南亚大事件"])
        self.assertEqual([button["text"] for button in rows[3]], ["昊天机器人", "联系昊天"])
        self.assertTrue(all(not any(char in button["text"] for char in "🎉🏨🛵🎬📣💬👤🤖")
                            for row in rows for button in row))
        self.assertEqual([button["url"] for button in rows[0]],
                         ["https://t.me/haotianhd99988866", "https://t.me/+zuAAQWyth-xmN2Q1"])
        self.assertEqual([button["style"] for button in rows[1]], ["success", "primary", "success"])
        self.assertEqual([button["url"] for button in rows[1]],
                         [navigation.DELIVERY_MENU_URL, "https://t.me/cryymk", navigation.VENUE_MENU_URL])
        self.assertEqual(rows[2][0]["url"], "https://t.me/haotiancm99988866")
        self.assertEqual([button["url"] for button in rows[3]],
                         ["https://t.me/haotianzhaopian_bot", "https://t.me/haotian99988866"])
        urls = [button["url"] for row in rows for button in row]
        self.assertEqual(len(urls), 8)
        self.assertIn("https://t.me/wnshs01", urls)
        self.assertNotIn("https://t.me/haotianxp999888666", urls)
        self.assertNotIn("https://t.me/haotianxp", urls)
        self.assertNotIn("https://t.me/htwssp", urls)
        self.assertEqual(urls.count("https://t.me/haotianzhaopian_bot"), 1)
        for url in ("https://t.me/nhlg01", "https://t.me/mingxi03", "https://t.me/sbhui01",
                    "https://t.me/dlts02", "https://t.me/haotianydl99988866", "https://t.me/dihao02",
                    "https://t.me/haotianws99988866", "https://t.me/haotiantk99988866",
                    "https://t.me/jinb201"):
            self.assertNotIn(url, urls)

    def test_channel_keyboard_uses_first_level_menu(self):
        rows = navigation.channel_keyboard().to_dict()["inline_keyboard"]
        self.assertEqual([len(row) for row in rows], [2, 3, 3])
        self.assertEqual([button["text"] for button in rows[0]], ["推荐服务", "昊天西港信息服务"])
        self.assertEqual([button["text"] for button in rows[1]], ["西港外送", "西港会所", "金边外送"])
        self.assertEqual([button["text"] for button in rows[2]], ["小程序", "吉隆坡外送", "联系昊天"])
        self.assertEqual([button["style"] for button in rows[0]], ["primary", "primary"])
        self.assertEqual([button["style"] for button in rows[1]], ["danger", "danger", "danger"])
        self.assertEqual([button["style"] for button in rows[2]], ["success", "danger", "success"])
        self.assertEqual([button["url"] for button in rows[0]],
                         ["https://t.me/+zuAAQWyth-xmN2Q1", "https://t.me/haotianjinbian99988866"])
        self.assertEqual([button["url"] for button in rows[1]],
                         ["https://t.me/qihaogg01", "https://t.me/wnshs01", "https://t.me/jbwa101"])
        self.assertEqual([button["url"] for button in rows[2]],
                         ["https://t.me/haotianzhaopian_bot?startapp=venue",
                          "https://t.me/haotianhd99988866", "https://t.me/haotian99988866"])
        urls = [button["url"] for row in rows for button in row]
        self.assertEqual(len(urls), 8)
        self.assertNotIn("https://t.me/haotianxp999888666", urls)

    def test_venue_and_delivery_submenus_keep_all_destinations(self):
        venue_rows = navigation.venue_keyboard().to_dict()["inline_keyboard"]
        self.assertEqual([len(row) for row in venue_rows], [3, 3, 2, 3, 3])
        self.assertEqual([button["text"] for row in venue_rows for button in row],
                         ["帝豪会所", "五象会所", "大浪会所",
                          "名玺会所", "名玺按摩", "名玺KTV",
                          "推荐服务", "昊天西港信息服务",
                          "吉隆坡外送", "西港外送", "金边外送",
                          "小程序", "返回导航", "联系昊天"])
        self.assertEqual([button["url"] for row in venue_rows for button in row],
                         ["https://t.me/dihao02", "https://t.me/haotianydl99988866",
                          "https://t.me/dlts02",
                          "https://t.me/mingxi03", "https://t.me/nhlg01",
                          "https://t.me/sbhui01",
                          "https://t.me/+zuAAQWyth-xmN2Q1", "https://t.me/haotianjinbian99988866",
                          "https://t.me/haotianhd99988866", "https://t.me/qihaogg01",
                          "https://t.me/jbwa101",
                          "https://t.me/haotianzhaopian_bot?startapp=venue",
                          "https://t.me/haotianyl99988866", "https://t.me/haotian99988866"])
        self.assertEqual([button["style"] for button in venue_rows[0]],
                         ["primary", "primary", "primary"])
        self.assertEqual([button["style"] for button in venue_rows[1]],
                         ["primary", "primary", "primary"])
        self.assertEqual([button["style"] for button in venue_rows[2]], ["primary", "primary"])
        self.assertEqual([button["style"] for button in venue_rows[3]],
                         ["danger", "danger", "danger"])
        self.assertEqual([button["style"] for button in venue_rows[4]],
                         ["success", "primary", "success"])

        activity_rows = navigation.activity_keyboard().to_dict()["inline_keyboard"]
        self.assertEqual([len(row) for row in activity_rows], [2, 3, 3])
        self.assertEqual([button["text"] for row in activity_rows for button in row],
                         ["推荐服务", "昊天西港信息服务",
                          "西港会所", "西港外送", "金边外送",
                          "小程序", "返回导航", "联系昊天"])
        self.assertEqual([button["url"] for row in activity_rows for button in row],
                         ["https://t.me/+zuAAQWyth-xmN2Q1", "https://t.me/haotianjinbian99988866",
                          "https://t.me/wnshs01", "https://t.me/qihaogg01",
                          "https://t.me/jbwa101",
                          "https://t.me/haotianzhaopian_bot?startapp=venue",
                          "https://t.me/haotianyl99988866", "https://t.me/haotian99988866"])
        self.assertEqual([button["style"] for button in activity_rows[0]], ["primary", "primary"])
        self.assertEqual([button["style"] for button in activity_rows[1]],
                         ["danger", "danger", "danger"])
        self.assertEqual([button["style"] for button in activity_rows[2]],
                         ["success", "primary", "success"])

        kh_rows = navigation.kh_keyboard().to_dict()["inline_keyboard"]
        self.assertEqual([len(row) for row in kh_rows], [2, 3, 3])
        self.assertEqual([button["text"] for row in kh_rows for button in row],
                         ["推荐服务", "昊天西港信息服务",
                          "西港会所", "西港外送", "吉隆坡外送",
                          "小程序", "返回导航", "联系昊天"])
        self.assertEqual([button["url"] for row in kh_rows for button in row],
                         ["https://t.me/+zuAAQWyth-xmN2Q1", "https://t.me/haotianjinbian99988866",
                          "https://t.me/wnshs01", "https://t.me/qihaogg01",
                          "https://t.me/haotianhd99988866",
                          "https://t.me/haotianzhaopian_bot?startapp=venue",
                          "https://t.me/haotianyl99988866", "https://t.me/haotian99988866"])
        self.assertEqual([button["style"] for button in kh_rows[0]], ["primary", "primary"])
        self.assertEqual([button["style"] for button in kh_rows[1]],
                         ["danger", "danger", "danger"])
        self.assertEqual([button["style"] for button in kh_rows[2]],
                         ["success", "primary", "success"])

        delivery_rows = without_check(self, navigation.delivery_keyboard().to_dict()["inline_keyboard"])
        self.assertEqual([len(row) for row in delivery_rows], [3, 3, 3])
        self.assertEqual([button["text"] for row in delivery_rows for button in row],
                         ["🚘 170", "🚘 180", "🚘 160", "东南亚大事件", "西港会所",
                          "福利专区", "导航首页", "昊天机器人", "联系昊天"])
        self.assertEqual([button["url"] for row in delivery_rows for button in row],
                         ["https://t.me/haotianws99988866", "https://t.me/haotiantk99988866",
                          "https://t.me/jinb201", "https://t.me/haotiancm99988866",
                          navigation.VENUE_MENU_URL, "https://t.me/cryymk",
                          "https://t.me/haotianyl99988866", "https://t.me/haotianzhaopian_bot",
                          "https://t.me/haotian99988866"])
        self.assertEqual([button["style"] for button in delivery_rows[0]],
                         ["primary", "primary", "primary"])
        self.assertEqual([button["style"] for button in delivery_rows[1]],
                         ["primary", "success", "primary"])
        self.assertTrue(all(button["style"] == "primary" for button in delivery_rows[2]))

    def test_channel_navigation_keyboards_are_selected_by_chat(self):
        rows = without_check(self, navigation.channel_navigation_keyboard().to_dict()["inline_keyboard"])
        self.assertEqual([len(row) for row in rows], [3, 2, 2])
        self.assertEqual([button["text"] for row in rows for button in row],
                         ["西港外送", "福利专区", "西港会所", "东南亚大事件",
                          "导航首页", "昊天机器人", "联系昊天"])
        self.assertEqual([button["url"] for row in rows for button in row],
                         [navigation.DELIVERY_MENU_URL, "https://t.me/cryymk", navigation.VENUE_MENU_URL,
                          "https://t.me/haotiancm99988866", "https://t.me/haotianyl99988866",
                          "https://t.me/haotianzhaopian_bot", "https://t.me/haotian99988866"])
        for chat_id, keyboard in (
            (navigation.FEEDBACK_CHANNEL_ID, navigation.channel_navigation_keyboard()),
            (navigation.WELFARE_CHANNEL_ID, navigation.welfare_keyboard()),
            *((chat_id, navigation.venue_subchannel_keyboard())
              for chat_id in navigation.VENUE_SUBCHANNEL_IDS
              if chat_id not in navigation.NO_AUTO_NAVIGATION_CHANNEL_IDS),
            *((chat_id, navigation.delivery_subchannel_keyboard())
              for chat_id in navigation.DELIVERY_SUBCHANNEL_IDS
              if chat_id not in navigation.NO_AUTO_NAVIGATION_CHANNEL_IDS),
        ):
            self.assertEqual(navigation.auto_navigation_keyboard(chat_id).to_dict(),
                             keyboard.to_dict())
        for chat_id in (
            navigation.ACTIVITY_CHANNEL_ID, navigation.KH_CHANNEL_ID,
            navigation.VENUE_CHANNEL_ID, navigation.DELIVERY_CHANNEL_ID,
            navigation.CHANNEL_ID, -1005904427825, -1005863266410,
        ):
            self.assertIn(chat_id, navigation.NO_AUTO_NAVIGATION_CHANNEL_IDS)
            self.assertFalse(navigation.accepts(message(chat=chat_id)))
        self.assertEqual(navigation.VENUE_SUBCHANNEL_IDS, {
            int(channel_id) for channel_id, config in LISTEN_CHANNELS.items()
            if config["venue_id"] in range(1, 7)
        })
        venue_subchannel_rows = without_check(self, navigation.venue_subchannel_keyboard().to_dict()["inline_keyboard"])
        self.assertEqual([[button["text"] for button in row] for row in venue_subchannel_rows], [
            ["东南亚大事件", "西港外送", "福利专区"],
            ["导航首页", "昊天机器人", "联系昊天"],
        ])
        self.assertEqual([[button["url"] for button in row] for row in venue_subchannel_rows], [
            ["https://t.me/haotiancm99988866", navigation.DELIVERY_MENU_URL, "https://t.me/cryymk"],
            ["https://t.me/haotianyl99988866", "https://t.me/haotianzhaopian_bot",
             "https://t.me/haotian99988866"],
        ])
        self.assertEqual([[button["style"] for button in row] for row in venue_subchannel_rows], [
            ["primary", "success", "primary"],
            ["primary", "primary", "primary"],
        ])
        subchannel_rows = without_check(self, navigation.delivery_subchannel_keyboard().to_dict()["inline_keyboard"])
        self.assertEqual([[button["text"] for button in row] for row in subchannel_rows], [
            ["东南亚大事件", "西港会所", "福利专区"],
            ["导航首页", "昊天机器人", "联系昊天"],
        ])
        self.assertEqual([[button["url"] for button in row] for row in subchannel_rows], [
            ["https://t.me/haotiancm99988866", navigation.VENUE_MENU_URL, "https://t.me/cryymk"],
            ["https://t.me/haotianyl99988866", "https://t.me/haotianzhaopian_bot",
             "https://t.me/haotian99988866"],
        ])
        with self.assertRaises(ValueError):
            navigation.auto_navigation_keyboard(-100)

    def test_welfare_keyboard_uses_eight_rows_and_requested_links(self):
        rows = without_check(self, navigation.welfare_keyboard().to_dict()["inline_keyboard"])
        self.assertEqual([len(row) for row in rows], [2, 1, 3, 3, 3, 1, 1, 1])
        self.assertEqual([[button["text"] for button in row] for row in rows], [
            ["Ai动漫小说", "音乐收藏"],
            ["电影|电视剧|动漫|动漫|综艺"],
            ["日本高清AV", "欧美高清AV", "韩国三级"],
            ["国产AV", "国产视频", "国产三级片"],
            ["模特私拍", "会所探花", "网红主播大秀"],
            ["东南亚大事件"],
            ["西港导航"],
            ["联系昊天"],
        ])
        self.assertEqual([[button["url"] for button in row] for row in rows], [
            ["https://t.me/htwssp", "https://t.me/haotiandkhy99988866"],
            ["https://t.me/haotianyingyuan"],
            ["https://t.me/rhgqTg", "https://t.me/omgqTg", "https://t.me/hgsjtg"],
            ["https://t.me/gcceTg", "https://t.me/haotianyl299988866", "https://t.me/gcsjht"],
            ["https://t.me/jpmtTG", "https://t.me/gcthTg", "https://t.me/dydsjdm"],
            ["https://t.me/haotiancm99988866"],
            ["https://t.me/haotianyl99988866"],
            ["https://t.me/haotian99988866"],
        ])
        self.assertEqual(navigation.auto_navigation_keyboard(navigation.WELFARE_CHANNEL_ID).to_dict(),
                         navigation.welfare_keyboard().to_dict())

    def test_news_keyboard_uses_two_rows_of_plain_text_buttons(self):
        all_rows = navigation.news_keyboard().to_dict()["inline_keyboard"]
        rows = without_check(self, all_rows)
        self.assertEqual([[button["text"] for button in row] for row in rows], [
            ["西港外送", "福利专区", "西港会所"],
            ["导航首页", "昊天机器人", "联系昊天"],
        ])
        self.assertEqual([[button["style"] for button in row] for row in rows], [
            ["success", "primary", "success"],
            ["primary", "success", "primary"],
        ])
        self.assertEqual([[button["url"] for button in row] for row in rows], [
            [navigation.DELIVERY_MENU_URL, "https://t.me/cryymk", navigation.VENUE_MENU_URL],
            ["https://t.me/haotianyl99988866", "https://t.me/haotianzhaopian_bot",
             "https://t.me/haotian99988866"],
        ])
        self.assertEqual(navigation.NEWS_BUTTONS, tuple(
            (button["text"], button["url"]) for row in all_rows for button in row
        ))

    def test_only_target_messages_owner_group_posts_and_supported_media(self):
        owner = SimpleNamespace(id=123, is_bot=False)
        with patch("post_navigation.admin_ids", return_value=[123]):
            for kind in ("text", "photo", "video"):
                post = message()
                post.content_type = kind
                self.assertFalse(navigation.accepts(post))
                self.assertTrue(navigation.accepts(message(chat=navigation.GROUP_ID, user=owner)))
            for post in (message(chat=-100999), message(chat=navigation.GROUP_ID),
                         message(chat=navigation.GROUP_ID, user=SimpleNamespace(id=456, is_bot=False)),
                         message(user=SimpleNamespace(id=1, is_bot=True)),
                         message(chat=navigation.CHANNEL_ID)):
                self.assertFalse(navigation.accepts(post))
            for attr, value in (("is_automatic_forward", True), ("via_bot", owner),
                                ("text", navigation.NAVIGATION_TEXT), ("content_type", "new_chat_members")):
                post = message(chat=navigation.GROUP_ID, user=owner)
                setattr(post, attr, value)
                self.assertFalse(navigation.accepts(post))

    def test_auto_navigation_channels_accept_future_channel_posts(self):
        for chat_id in navigation.AUTO_NAVIGATION_CHANNEL_IDS:
            for content_type in ("text", "photo", "document", "video"):
                post = message(chat=chat_id)
                post.content_type = content_type
                expected = not (
                    chat_id in navigation.NO_AUTO_NAVIGATION_CHANNEL_IDS
                    or (chat_id in (int(navigation.MINGXI_CHANNEL_ID), navigation.MASSAGE_CHANNEL_ID)
                        and content_type == "photo")
                )
                self.assertEqual(navigation.accepts(post), expected)
            for attr, value in (("is_automatic_forward", True), ("via_bot", object())):
                post = message(chat=chat_id)
                post.content_type = "video"
                setattr(post, attr, value)
                self.assertEqual(navigation.accepts(post), chat_id not in navigation.NO_AUTO_NAVIGATION_CHANNEL_IDS)
        post = message(chat=navigation.FEEDBACK_CHANNEL_ID, user=SimpleNamespace(id=1, is_bot=True))
        self.assertFalse(navigation.accepts(post))

    def test_mingxi_and_massage_photos_do_not_enqueue_navigation(self):
        for chat in (int(navigation.MINGXI_CHANNEL_ID), navigation.MASSAGE_CHANNEL_ID):
            for album in (None, "album-1"):
                self.assertFalse(navigation.accepts(message(chat=chat, album=album)))
        for content_type in ("text", "video"):
            post = message(chat=navigation.MASSAGE_CHANNEL_ID)
            post.content_type = content_type
            self.assertTrue(navigation.accepts(post))

    def test_disabled_hub_channels_skip_single_posts_albums_and_already_queued_jobs(self):
        channels = {-1002219327758, -1002242032486, -1002242001555,
                    -1002219602447, -1002257887031, -1002433638615,
                    navigation.ACTIVITY_CHANNEL_ID, navigation.KH_CHANNEL_ID,
                    navigation.VENUE_CHANNEL_ID, navigation.DELIVERY_CHANNEL_ID,
                    navigation.CHANNEL_ID, -1005904427825, -1005863266410}
        self.assertEqual(navigation.NO_AUTO_NAVIGATION_CHANNEL_IDS, channels)
        bot = Mock()
        for chat_id in channels:
            for album in (None, "album-1"):
                self.assertFalse(navigation.accepts(message(chat=chat_id, album=album)))
                row = {"chat_id": chat_id, "post_key": "album:1" if album else "message:1",
                       "first_message_id": 1, "last_message_id": 1}
                with patch("post_navigation.update") as update:
                    navigation.deliver(bot, row)
                update.assert_called_once_with(row, "skipped", "Automatic navigation disabled for this channel")
        bot.edit_message_reply_markup.assert_not_called()
        bot.send_message.assert_not_called()

    def test_group_replies_and_channel_companions(self):
        bot = Mock()
        bot.send_message.return_value = SimpleNamespace(message_id=9)
        bot.edit_message_reply_markup.return_value = SimpleNamespace(message_id=1)
        row = {"chat_id": navigation.GROUP_ID, "post_key": "message:1", "first_message_id": 1}
        with patch("post_navigation.update") as update:
            navigation.deliver(bot, row)
            update.assert_called_once_with(row, "sent", result_id=9)
        options = bot.send_message.call_args.kwargs
        self.assertTrue(options["disable_notification"])
        self.assertEqual(options["reply_parameters"].message_id, 1)
        self.assertFalse(options["reply_parameters"].allow_sending_without_reply)
        self.assertEqual(options["reply_markup"].to_dict(), navigation.keyboard().to_dict())
        row = {"chat_id": navigation.CHANNEL_ID, "post_key": "album:12", "first_message_id": 1,
               "album_captions": json.dumps({"1": {"text": "", "entities": []}})}
        with patch("post_navigation.update") as update:
            navigation.deliver(bot, row)
            update.assert_called_once_with(row, "skipped", "Automatic navigation disabled for this channel")
        bot.send_message.assert_called_once()

    def test_target_handlers_precede_existing_photo_and_text_handlers(self):
        import main
        for handlers in (main.bot.message_handlers, main.bot.channel_post_handlers):
            navigation_index = next(i for i, item in enumerate(handlers)
                                    if item["function"] == main.handle_post_navigation)
            photo_index = next(i for i, item in enumerate(handlers)
                               if item["function"] == main.handle_photo_message)
            text_index = next(i for i, item in enumerate(handlers)
                              if item["function"] == main.handle_attendance_text)
            self.assertLess(navigation_index, photo_index)
            self.assertLess(navigation_index, text_index)
        with patch("post_navigation.enqueue") as enqueue:
            main.handle_post_navigation(message())
        enqueue.assert_called_once()
        auto_post = message(chat=navigation.FEEDBACK_CHANNEL_ID)
        auto_post.content_type = "document"
        with patch("post_navigation.enqueue") as enqueue:
            result = main.handle_post_navigation(auto_post)
        enqueue.assert_called_once_with(auto_post)
        self.assertIsInstance(result, main.ContinueHandling)

    def test_rate_limit_and_unknown_send_do_not_duplicate(self):
        bot = Mock()
        row = {"chat_id": navigation.FEEDBACK_CHANNEL_ID, "post_key": "album:1", "first_message_id": 1,
               "last_message_id": 1,
               "album_captions": json.dumps({"1": {"text": "介绍", "entities": []}})}
        cases = (
            (apihelper.ApiTelegramException("sendMessage", None, {
                "error_code": 429, "description": "limited", "parameters": {"retry_after": 45}}),
             "queued", 45),
            (apihelper.ApiTelegramException("sendMessage", None, {
                "error_code": 403, "description": "forbidden"}), "failed", 0),
            (ConnectionError("offline"), "uncertain", 0),
        )
        for error, expected, wait in cases:
            with self.subTest(expected=expected), patch("post_navigation.update") as update, \
                    self.assertLogs("post_navigation"):
                bot.send_message.side_effect = error
                navigation.deliver(bot, row)
                self.assertEqual(update.call_args.args[1], expected)
                if wait:
                    self.assertEqual(update.call_args.kwargs["retry_seconds"], wait)

    def test_single_channel_post_only_changes_keyboard_not_original_content(self):
        bot = Mock()
        bot.edit_message_reply_markup.return_value = True
        row = {"chat_id": navigation.CHANNEL_ID, "post_key": "message:1", "first_message_id": 1}
        with patch("post_navigation.update") as update:
            navigation.deliver(bot, row)
        update.assert_called_once_with(row, "skipped", "Automatic navigation disabled for this channel")
        bot.send_message.assert_not_called()
        bot.edit_message_reply_markup.assert_not_called()

    def test_auto_navigation_posts_use_the_channel_specific_keyboard(self):
        bot = Mock()
        bot.edit_message_reply_markup.return_value = True
        rows = (
            {"chat_id": navigation.FEEDBACK_CHANNEL_ID, "post_key": "message:801",
             "first_message_id": 801, "last_message_id": 801},
            {"chat_id": navigation.WELFARE_CHANNEL_ID, "post_key": "message:2001",
             "first_message_id": 2001, "last_message_id": 2001},
            {"chat_id": -1002324026180, "post_key": "message:1401",
             "first_message_id": 1401, "last_message_id": 1401},
            {"chat_id": -1002323001411, "post_key": "message:1501",
             "first_message_id": 1501, "last_message_id": 1501},
            {"chat_id": -1002442225595, "post_key": "message:1601",
             "first_message_id": 1601, "last_message_id": 1601},
        )
        expected_row_lengths = (
            [3, 2, 2], [2, 1, 3, 3, 3, 1, 1, 1],
        ) + ([3, 3],) * 3
        for row, expected_message_id, expected_lengths in zip(
                rows, (801, 2001, 1401, 1501, 1601), expected_row_lengths):
            with patch("post_navigation.update") as update:
                navigation.deliver(bot, row)
            self.assertEqual(bot.edit_message_reply_markup.call_args.kwargs["message_id"],
                             expected_message_id)
            markup = bot.edit_message_reply_markup.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"]
            self.assertEqual([len(button_row) for button_row in without_check(self, markup)], expected_lengths)
            update.assert_called_once_with(row, "sent", result_id=expected_message_id)
            bot.reset_mock()
        bot.send_message.assert_not_called()

    def test_feedback_album_sends_caption_with_buttons_then_removes_original(self):
        bot = Mock()
        bot.send_message.return_value = SimpleNamespace(message_id=803)
        row = {"chat_id": navigation.FEEDBACK_CHANNEL_ID, "post_key": "album:grp",
               "first_message_id": 801, "last_message_id": 802,
               "album_captions": json.dumps({
                   "801": {"text": "😀介绍", "entities": [{"type": "bold", "offset": 2, "length": 2}]},
                   "802": {"text": "", "entities": []},
               })}
        with patch("post_navigation.update") as update, patch("post_navigation._album_unchanged", return_value=True):
            navigation.deliver(bot, row)
        self.assertEqual(bot.send_message.call_args.args, (navigation.FEEDBACK_CHANNEL_ID, "😀介绍"))
        self.assertEqual(bot.send_message.call_args.kwargs["entities"][0].offset, 2)
        self.assertEqual(bot.send_message.call_args.kwargs["reply_markup"].to_dict(),
                         navigation.channel_navigation_keyboard().to_dict())
        bot.edit_message_reply_markup.assert_not_called()
        bot.edit_message_caption.assert_called_once_with(
            "", chat_id=navigation.FEEDBACK_CHANNEL_ID, message_id=801, timeout=20)
        self.assertEqual(update.call_args.args[1], "sent")

    def test_feedback_album_without_caption_is_skipped(self):
        bot = Mock()
        row = {"chat_id": navigation.FEEDBACK_CHANNEL_ID, "post_key": "album:grp",
               "first_message_id": 801, "last_message_id": 802,
               "album_captions": json.dumps({"801": {"text": "", "entities": []},
                                             "802": {"text": "", "entities": []}})}
        with patch("post_navigation.update") as update:
            navigation.deliver(bot, row)
        update.assert_called_once_with(row, "skipped", "Album has no caption")
        bot.send_message.assert_not_called()
        bot.edit_message_reply_markup.assert_not_called()
        bot.edit_message_caption.assert_not_called()

    def test_feedback_album_does_not_remove_caption_if_send_fails(self):
        bot = Mock()
        bot.send_message.side_effect = ConnectionError("unknown")
        row = {"chat_id": navigation.FEEDBACK_CHANNEL_ID, "post_key": "album:grp",
               "first_message_id": 801, "last_message_id": 802,
               "album_captions": json.dumps({"801": {"text": "介绍", "entities": []}})}
        with patch("post_navigation.update") as update, self.assertLogs("post_navigation"):
            navigation.deliver(bot, row)
        self.assertEqual(update.call_args.args[1], "uncertain")
        bot.edit_message_caption.assert_not_called()

    def test_album_captions_move_to_button_message_after_confirmed_send(self):
        bot = Mock()
        bot.send_message.return_value = SimpleNamespace(message_id=9)
        row = {"chat_id": navigation.FEEDBACK_CHANNEL_ID, "post_key": "album:1", "first_message_id": 1,
               "last_message_id": 2,
               "album_captions": json.dumps({
                   "1": {"text": "😀介绍", "entities": [{"type": "bold", "offset": 2, "length": 2}]},
                   "2": {"text": "详情", "entities": [{"type": "italic", "offset": 0, "length": 2}]},
               })}
        with patch("post_navigation.update") as update, patch("post_navigation._album_unchanged", return_value=True), \
                patch("post_navigation.time.sleep") as sleep:
            navigation.deliver(bot, row)
        self.assertEqual(bot.send_message.call_args.args[1], "😀介绍\n\n详情")
        self.assertEqual([entity.offset for entity in bot.send_message.call_args.kwargs["entities"]], [2, 6])
        self.assertEqual([call.kwargs["message_id"] for call in bot.edit_message_caption.call_args_list], [1, 2])
        sleep.assert_called_once_with(5)
        self.assertEqual(update.call_args.args[1], "sent")

    def test_caption_is_never_removed_on_send_failure_or_edit_during_send(self):
        row = {"chat_id": navigation.FEEDBACK_CHANNEL_ID, "post_key": "album:1", "first_message_id": 1,
               "last_message_id": 1,
               "album_captions": json.dumps({"1": {"text": "介绍", "entities": []}})}
        bot = Mock()
        bot.send_message.side_effect = ConnectionError("unknown")
        with patch("post_navigation.update") as update, self.assertLogs("post_navigation"):
            navigation.deliver(bot, row)
        self.assertEqual(update.call_args.args[1], "uncertain")
        bot.edit_message_caption.assert_not_called()
        bot.reset_mock()
        bot.send_message.side_effect = None
        bot.send_message.return_value = SimpleNamespace(message_id=9)
        with patch("post_navigation.update") as update, patch("post_navigation._album_unchanged", return_value=False), \
                self.assertLogs("post_navigation"):
            navigation.deliver(bot, row)
        bot.edit_message_caption.assert_not_called()
        self.assertEqual(update.call_args.args[1], "uncertain")
        self.assertEqual(update.call_args.kwargs["result_id"], 9)

    def test_excess_album_caption_is_not_sent_or_removed(self):
        bot = Mock()
        row = {"chat_id": navigation.FEEDBACK_CHANNEL_ID, "post_key": "album:1", "first_message_id": 1,
               "last_message_id": 1,
               "album_captions": json.dumps({"1": {"text": "😀" * 2049, "entities": []}})}
        with patch("post_navigation.update") as update, self.assertLogs("post_navigation"):
            navigation.deliver(bot, row)
        self.assertEqual(update.call_args.args[1], "failed")
        bot.send_message.assert_not_called()
        bot.edit_message_caption.assert_not_called()


class NavigationQueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = get_conn()
        cls.database = "test_navigation_" + uuid.uuid4().hex[:16]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(host=cls.root.host, port=cls.root.port, user=cls.root.user,
                                   password=cls.root.password, database=cls.database, charset="utf8mb4",
                                   cursorclass=pymysql.cursors.DictCursor)

        cls.connect = staticmethod(connect)
        patcher = patch("post_navigation.get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        navigation.ensure_tables()
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE channel_announcements (id BIGINT PRIMARY KEY,"
                            " message_ids JSON,enabled INT,published_at DATETIME,media JSON)")
            conn.commit()
        finally:
            conn.close()

    @classmethod
    def cleanup_database(cls):
        with cls.root.cursor() as cur:
            cur.execute(f"DROP DATABASE `{cls.database}`")
        cls.root.close()

    def sql(self, query, args=()):
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute(query, args)
                rows = cur.fetchall() if cur.description else []
            conn.commit()
            return rows
        finally:
            conn.close()

    def setUp(self):
        self.sql("DELETE FROM post_navigation_jobs")
        self.sql("DELETE FROM channel_announcements")
        self.sql("UPDATE post_navigation_policy SET enabled_at=DATE_ADD(UTC_TIMESTAMP(),INTERVAL 1 DAY)")

    def test_news_backfill_new_items_and_three_buttons_are_idempotent(self):
        self.sql("INSERT INTO channel_announcements (id,message_ids,enabled,published_at) VALUES"
                 " (1,'[101]',1,UTC_TIMESTAMP()),(2,'[102,103]',1,UTC_TIMESTAMP()),"
                 " (3,'[104]',0,UTC_TIMESTAMP()),"
                 " (4,'[105]',1,DATE_SUB(UTC_TIMESTAMP(),INTERVAL 73 HOUR))")
        navigation.enqueue_recent_news()
        navigation.enqueue_recent_news()
        jobs = self.sql("SELECT * FROM post_navigation_jobs ORDER BY post_key")
        self.assertEqual(len(jobs), 2)
        bot = Mock()
        bot.edit_message_reply_markup.return_value = SimpleNamespace(message_id=101)
        bot.send_message.return_value = SimpleNamespace(message_id=200)
        navigation.deliver(bot, jobs[0])
        navigation.deliver(bot, jobs[1])
        rows = bot.edit_message_reply_markup.call_args.kwargs["reply_markup"].to_dict()["inline_keyboard"]
        self.assertEqual([[button["text"] for button in row] for row in without_check(self, rows)], [
            ["西港外送", "福利专区", "西港会所"],
            ["导航首页", "昊天机器人", "联系昊天"],
        ])
        bot.send_message.assert_not_called()

    def test_new_album_never_sends_standalone_reply(self):
        self.sql("UPDATE post_navigation_policy SET enabled_at=DATE_SUB(UTC_TIMESTAMP(),INTERVAL 1 SECOND)")
        self.sql("INSERT INTO channel_announcements (id,message_ids,enabled,published_at)"
                 " VALUES (1,'[101,102]',1,UTC_TIMESTAMP())")
        navigation.enqueue_recent_news()
        row = navigation.claim()
        bot = Mock()
        bot.send_message.return_value = SimpleNamespace(message_id=200)
        navigation.deliver(bot, row)
        bot.send_message.assert_not_called()
        bot.edit_message_reply_markup.assert_not_called()
        navigation.enqueue_recent_news()
        self.assertIsNone(navigation.claim())
        self.assertEqual(self.sql("SELECT status FROM post_navigation_jobs"), [{"status": "skipped"}])

    def test_album_followed_by_full_text_targets_text_message(self):
        self.sql("INSERT INTO channel_announcements VALUES"
                 " (1,'[101,102,103]',1,UTC_TIMESTAMP(),'[{\"kind\":\"photo\"},{\"kind\":\"video\"}]')")
        navigation.enqueue_recent_news()
        row = navigation.claim()
        self.assertEqual((row["first_message_id"], row["last_message_id"]), (103, 103))
        bot = Mock()
        bot.edit_message_reply_markup.return_value = SimpleNamespace(message_id=103)
        navigation.deliver(bot, row)
        bot.send_message.assert_not_called()
        self.assertEqual(bot.edit_message_reply_markup.call_args.kwargs["message_id"], 103)

    def test_album_aggregates_out_of_order_members_and_duplicate_updates(self):
        for ident in (3, 1, 2, 3):
            navigation.enqueue(message(ident=ident, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1"))
        rows = self.sql("SELECT * FROM post_navigation_jobs")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["first_message_id"], rows[0]["last_message_id"]), (1, 3))
        self.assertIsNone(navigation.claim())
        self.sql("UPDATE post_navigation_jobs SET due_at=UTC_TIMESTAMP()")
        row = navigation.claim()
        self.assertIsNotNone(row)
        self.assertIsNone(navigation.claim())
        navigation.update(row, "sent", result_id=100)
        navigation.enqueue(message(ident=4, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1"))
        self.assertIsNone(navigation.claim())
        self.assertEqual(self.sql("SELECT status,result_id FROM post_navigation_jobs"),
                         [{"status": "sent", "result_id": 100}])

    def test_album_captions_and_edits_are_saved_until_delivery(self):
        first = message(ident=1, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1")
        first.caption = "原说明"
        navigation.enqueue(first)
        navigation.enqueue(message(ident=2, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1"))
        first.caption = "修改后的说明"
        first.edit_date = 100
        navigation.capture_album_edit(first)
        first.caption = "过期的原说明"
        first.edit_date = None
        navigation.enqueue(first)
        row = self.sql("SELECT album_captions FROM post_navigation_jobs")[0]
        captions = json.loads(row["album_captions"])
        self.assertEqual(captions["1"]["text"], "修改后的说明")
        self.assertEqual(captions["2"]["text"], "")
        self.sql("UPDATE post_navigation_jobs SET status='sending'")
        first.caption = "发送期间修改"
        first.edit_date = 101
        navigation.capture_album_edit(first)
        self.assertEqual(self.sql("SELECT caption_changed FROM post_navigation_jobs")[0]["caption_changed"], 1)

    def test_feedback_album_captures_captions_and_edits(self):
        first = message(ident=801, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1")
        first.caption = "原说明"
        navigation.enqueue(first)
        navigation.enqueue(message(ident=802, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1"))
        first.caption = "修改后的说明"
        first.edit_date = 100
        navigation.capture_album_edit(first)
        captions = json.loads(self.sql("SELECT album_captions FROM post_navigation_jobs")[0]["album_captions"])
        self.assertEqual(captions["801"]["text"], "修改后的说明")
        self.assertEqual(captions["802"]["text"], "")
        self.sql("UPDATE post_navigation_jobs SET status='sending'")
        navigation.capture_album_edit(first)
        self.assertEqual(self.sql("SELECT caption_changed FROM post_navigation_jobs")[0]["caption_changed"], 0)
        first.caption = ""
        navigation.capture_album_edit(first)
        self.assertEqual(self.sql("SELECT caption_changed FROM post_navigation_jobs")[0]["caption_changed"], 1)

    def test_album_delivery_clears_captured_caption_only_after_success(self):
        first = message(ident=1, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1")
        first.caption = "频道原说明"
        navigation.enqueue(first)
        navigation.enqueue(message(ident=2, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1"))
        self.sql("UPDATE post_navigation_jobs SET due_at=UTC_TIMESTAMP()")
        row = navigation.claim()
        bot = Mock()
        bot.send_message.return_value = SimpleNamespace(message_id=3)
        navigation.deliver(bot, row)
        self.assertEqual(bot.send_message.call_args.args[1], "频道原说明")
        bot.edit_message_caption.assert_called_once_with(
            "", chat_id=navigation.FEEDBACK_CHANNEL_ID, message_id=1, timeout=20)
        result = self.sql("SELECT status,result_id,album_captions FROM post_navigation_jobs")
        self.assertEqual(result, [{"status": "sent", "result_id": 3, "album_captions": None}])

    def test_single_post_edit_requeues_when_buttons_missing(self):
        navigation.enqueue(message(ident=14701, chat=navigation.FEEDBACK_CHANNEL_ID))
        self.sql("UPDATE post_navigation_jobs SET status='sent',result_id=14701,due_at=UTC_TIMESTAMP()")
        edited = message(ident=14701, chat=navigation.FEEDBACK_CHANNEL_ID)
        edited.reply_markup = None
        navigation.capture_post_edit(edited)
        row = self.sql("SELECT status,error,result_id FROM post_navigation_jobs"
                       " WHERE post_key='message:14701'")[0]
        self.assertEqual(row["status"], "queued")
        self.assertIsNone(row["error"])
        self.sql("UPDATE post_navigation_jobs SET due_at=UTC_TIMESTAMP()")
        claimed = navigation.claim()
        self.assertEqual(claimed["post_key"], "message:14701")
        bot = Mock()
        bot.edit_message_reply_markup.return_value = SimpleNamespace(message_id=14701)
        navigation.deliver(bot, claimed)
        markup = bot.edit_message_reply_markup.call_args.kwargs["reply_markup"]
        self.assertEqual(markup.to_dict(), navigation.channel_navigation_keyboard().to_dict())

    def test_single_post_edit_skips_when_buttons_already_match(self):
        navigation.enqueue(message(ident=14701, chat=navigation.FEEDBACK_CHANNEL_ID))
        self.sql("UPDATE post_navigation_jobs SET status='sent',result_id=14701")
        edited = message(ident=14701, chat=navigation.FEEDBACK_CHANNEL_ID)
        edited.reply_markup = navigation.channel_navigation_keyboard()
        navigation.capture_post_edit(edited)
        self.assertEqual(self.sql("SELECT status FROM post_navigation_jobs"), [{"status": "sent"}])

    def test_single_post_edit_does_not_interrupt_sending(self):
        navigation.enqueue(message(ident=14701, chat=navigation.FEEDBACK_CHANNEL_ID))
        self.sql("UPDATE post_navigation_jobs SET status='sending',error='in flight'")
        edited = message(ident=14701, chat=navigation.FEEDBACK_CHANNEL_ID)
        edited.reply_markup = None
        navigation.capture_post_edit(edited)
        self.assertEqual(self.sql("SELECT status,error FROM post_navigation_jobs"),
                         [{"status": "sending", "error": "in flight"}])

    def test_disabled_hub_single_post_edit_does_not_requeue(self):
        for chat_id in (
            navigation.ACTIVITY_CHANNEL_ID, navigation.KH_CHANNEL_ID,
            navigation.VENUE_CHANNEL_ID, navigation.DELIVERY_CHANNEL_ID,
            navigation.CHANNEL_ID,
        ):
            with self.subTest(chat_id=chat_id):
                self.sql("DELETE FROM post_navigation_jobs")
                edited = message(ident=55, chat=chat_id)
                edited.reply_markup = None
                navigation.capture_post_edit(edited)
                self.assertEqual(len(self.sql("SELECT * FROM post_navigation_jobs")), 0)

    def test_single_post_edit_ignores_disabled_channels_and_albums(self):
        disabled = message(ident=9, chat=next(iter(navigation.NO_AUTO_NAVIGATION_CHANNEL_IDS)))
        disabled.reply_markup = None
        navigation.capture_post_edit(disabled)
        self.assertEqual(len(self.sql("SELECT * FROM post_navigation_jobs")), 0)
        album = message(ident=1, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1")
        album.caption = "相册说明"
        navigation.enqueue(album)
        album.caption = "改过的说明"
        album.edit_date = 10
        navigation.capture_post_edit(album)
        captions = json.loads(self.sql("SELECT album_captions FROM post_navigation_jobs")[0]["album_captions"])
        self.assertEqual(captions["1"]["text"], "改过的说明")

    def test_independent_posts_chats_and_restart_safety(self):
        navigation.enqueue(message(ident=1))
        navigation.enqueue(message(ident=2))
        navigation.enqueue(message(ident=1, chat=navigation.GROUP_ID))
        navigation.enqueue(message(ident=1))
        self.assertEqual(len(self.sql("SELECT * FROM post_navigation_jobs")), 3)
        self.sql("UPDATE post_navigation_jobs SET due_at=UTC_TIMESTAMP()")
        claimed = navigation.claim()
        with patch("post_navigation.threading.Thread") as thread:
            navigation.start_worker(Mock())
            thread.return_value.start.assert_called_once()
        states = self.sql("SELECT status FROM post_navigation_jobs WHERE chat_id=%s AND post_key=%s",
                          (claimed["chat_id"], claimed["post_key"]))
        self.assertEqual(states, [{"status": "uncertain"}])
        self.assertIsNotNone(navigation.claim())

    def test_duplicate_does_not_extend_album_quiet_period(self):
        navigation.enqueue(message(ident=5, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1"))
        self.sql("UPDATE post_navigation_jobs SET due_at=UTC_TIMESTAMP()")
        navigation.enqueue(message(ident=5, chat=navigation.FEEDBACK_CHANNEL_ID, album="album1"))
        self.assertIsNotNone(navigation.claim())
