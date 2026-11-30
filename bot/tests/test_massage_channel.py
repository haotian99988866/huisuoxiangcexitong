from datetime import date, datetime
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import massage_channel
from telebot.apihelper import ApiTelegramException


def telegram_error(code, description):
    return ApiTelegramException("editMessageText", None, {
        "error_code": code, "description": description,
    })


class MassageChannelTests(unittest.TestCase):
    @patch.object(massage_channel, "current_shift_window", return_value=(
        datetime(2026, 11, 30, 6),
        datetime(2026, 11, 30, 18),
        "白班",
    ))
    @patch.object(massage_channel, "get_conn")
    def test_photo_attendance_code_is_merged_into_current_shift(
        self, get_conn, shift_window
    ):
        connection = get_conn.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {
            "id": 15,
            "duty_date": date(2026, 11, 30),
            "duty_shift": "白班",
            "technician_codes": "021",
        }

        attendance = massage_channel.record_photo_attendance_code(
            "029", datetime(2026, 11, 30, 12)
        )

        self.assertEqual(attendance["codes"], ["021", "029"])
        self.assertEqual(attendance["duty_date"], date(2026, 11, 30))
        update = cursor.execute.call_args_list[1]
        self.assertIn("UPDATE attendance_daily", update.args[0])
        self.assertEqual(update.args[1], ("021,029", datetime(2026, 11, 30, 12), 15))
        connection.commit.assert_called_once()

    @patch.object(massage_channel, "current_shift_window", return_value=(
        datetime(2026, 11, 30, 18),
        datetime(2026, 12, 1, 6),
        "晚班",
    ))
    @patch.object(massage_channel, "get_conn")
    def test_photo_without_draft_creates_shift_attendance_row(
        self, get_conn, shift_window
    ):
        connection = get_conn.return_value
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = None

        attendance = massage_channel.record_photo_attendance_code(
            "029", datetime(2026, 11, 30, 20)
        )

        insert = cursor.execute.call_args
        self.assertIn("INSERT INTO attendance_daily", insert.args[0])
        self.assertEqual(
            insert.args[1],
            (1, date(2026, 11, 30), "晚班", "029",
             datetime(2026, 11, 30, 20), "029", "029"),
        )
        self.assertEqual(attendance["codes"], ["029"])
        self.assertEqual(attendance["duty_date"], date(2026, 11, 30))
        service_cleanup = cursor.execute.call_args_list[1]
        self.assertIn("DELETE st", service_cleanup.args[0])
        self.assertEqual(service_cleanup.args[1], (1, date(2026, 11, 30)))
        connection.commit.assert_called_once()

    @patch.object(massage_channel, "get_conn")
    def test_photo_only_shift_roster_can_be_loaded_without_a_draft(self, get_conn):
        cursor = get_conn.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = None
        cursor.fetchall.return_value = [{"technician_code": "029"}]
        shift_start = datetime(2026, 11, 30, 18)
        shift_end = datetime(2026, 12, 1, 6)

        attendance = massage_channel._load_attendance_for_shift(
            shift_start, shift_end, "晚班"
        )

        self.assertEqual(attendance, {
            "duty_date": date(2026, 11, 30),
            "duty_shift": "晚班",
            "codes": ["029"],
        })

    @patch.object(massage_channel, "schedule_directory_refresh")
    @patch.object(massage_channel, "_directory_markup", return_value=MagicMock())
    @patch.object(massage_channel, "_wait_for_edit_slot")
    @patch.object(massage_channel, "_begin_attendance_send")
    @patch.object(massage_channel, "_delete_previous_attendance")
    @patch.object(massage_channel, "_set_state_message_id")
    @patch.object(massage_channel, "_state_message_id", return_value=5000)
    @patch.object(massage_channel, "get_conn")
    @patch.object(massage_channel, "_post_message_ids", return_value={"029": 4908})
    def test_photo_only_attendance_code_is_published_as_linked_unassigned_code(
        self, post_message_ids, get_conn, state, set_state, delete_previous,
        begin, wait, markup, schedule
    ):
        cur = get_conn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = []
        bot = MagicMock()
        bot.send_message.return_value.message_id = 6000

        result = massage_channel.publish_attendance(
            bot,
            {
                "duty_date": date(2026, 11, 30),
                "duty_shift": "白班",
                "codes": ["029"],
            },
            None,
        )

        self.assertEqual(result, 6000)
        text = bot.send_message.call_args.args[1]
        self.assertIn("<b>待分项</b>", text)
        self.assertIn(
            '<a href="https://t.me/c/2324026180/4908?single">029</a>',
            text,
        )
        post_message_ids.assert_called_once_with(["029"])
        schedule.assert_called_once_with(bot)

    def test_staff_caption_contains_current_services_and_prices(self):
        with patch.object(massage_channel, "_staff_services", return_value=[
            {
                "name": "柔式风情按摩",
                "price": "129.50",
                "duration": "80分钟",
            },
            {
                "name": "貂蝉风情采耳",
                "price": "139.00",
                "duration": "80分钟",
            },
        ]):
            text = massage_channel.staff_caption(6, "029")

        self.assertIn("工号：029", text)
        self.assertIn("柔式风情按摩", text)
        self.assertIn("价格：129.5美元｜时长：80分钟", text)
        self.assertNotIn("app.haotianzhushou.com", text)

    def test_staff_buttons_have_two_rows_and_preserve_links(self):
        rows = massage_channel._staff_markup(61, "121").to_dict()["inline_keyboard"]
        self.assertEqual([[button["text"] for button in row] for row in rows], [
            ["查看121详细档案", "西港会所导航"],
            ["昊天机器人助手", "联系昊天"],
        ])
        self.assertEqual(rows[0][0]["url"], "https://t.me/haotianzhaopian_bot?startapp=staff_1_61")
        self.assertEqual(rows[1][0]["url"], "https://t.me/haotianzhaopian_bot")

    def test_directory_and_attendance_buttons_use_venue_navigation(self):
        rows = massage_channel._directory_markup().to_dict()["inline_keyboard"]
        self.assertEqual([[button["text"] for button in row] for row in rows], [
            ["东南亚大事件", "外送", "福利专区"],
            ["返回导航页", "机器人助理", "联系昊天"],
        ])
        self.assertEqual(rows[0][1]["url"], "https://t.me/qihaogg01/24437")
        self.assertEqual(rows[0][1]["style"], "success")

    @patch.object(massage_channel, "schedule_directory_refresh")
    @patch.object(massage_channel, "_staff_markup", return_value=MagicMock())
    @patch.object(massage_channel, "staff_caption", return_value="caption")
    @patch.object(massage_channel, "_edit_caption")
    @patch.object(massage_channel, "register_post")
    def test_staff_post_updates_existing_caption_in_place(
        self, register, edit, caption, markup, schedule
    ):
        bot = MagicMock()

        massage_channel.sync_staff_post(bot, 6, "029", 4908)

        register.assert_called_once_with(6, "029", 4908)
        edit.assert_called_once_with(
            bot, 4908, "caption", markup.return_value
        )
        schedule.assert_called_once_with(bot)
        bot.send_message.assert_not_called()

    @patch.object(massage_channel, "_directory_markup", return_value=MagicMock())
    @patch.object(massage_channel, "directory_text", return_value="目录")
    @patch.object(massage_channel, "_edit_text")
    @patch.object(massage_channel, "_state_message_id", return_value=4939)
    def test_directory_edits_existing_message_without_reposting(
        self, state, edit, text, markup
    ):
        bot = MagicMock()

        self.assertEqual(massage_channel.refresh_directory(bot), 4939)

        edit.assert_called_once_with(
            bot, 4939, "目录", markup.return_value
        )
        bot.send_message.assert_not_called()

    def test_attendance_code_links_leave_unarchived_codes_as_text(self):
        text = massage_channel._attendance_code_links(
            ["002", "unknown"], {"002": 4909}
        )

        self.assertIn("https://t.me/c/2324026180/4909?single", text)
        self.assertIn(">002</a>", text)
        self.assertTrue(text.endswith("unknown"))

    @patch.object(massage_channel, "_state_message_id", return_value=-1)
    @patch.object(massage_channel, "get_conn")
    @patch.object(massage_channel, "_post_message_ids", return_value={})
    def test_uncertain_send_does_not_send_or_delete_again(self, posts, get_conn, state):
        get_conn.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value = []
        bot = MagicMock()
        with self.assertRaisesRegex(RuntimeError, "发送结果未确认"):
            massage_channel.publish_attendance(
                bot, {"duty_date": date(2026, 11, 27), "duty_shift": "晚班"}, None
            )
        bot.send_message.assert_not_called()
        bot.delete_message.assert_not_called()

    @patch.object(massage_channel, "_wait_for_edit_slot")
    @patch.object(massage_channel, "_begin_attendance_send")
    @patch.object(massage_channel, "_delete_previous_attendance")
    @patch.object(massage_channel, "_state_message_id", return_value=None)
    @patch.object(massage_channel, "get_conn")
    @patch.object(massage_channel, "_post_message_ids", return_value={})
    def test_send_timeout_preserves_uncertain_state_and_draft(self, posts, get_conn, state, delete_previous, begin, wait):
        get_conn.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value = []
        bot = MagicMock()
        bot.send_message.side_effect = TimeoutError("send result unknown")
        draft = SimpleNamespace(chat=SimpleNamespace(id=-1002324026180), message_id=7000)
        with self.assertRaises(TimeoutError):
            massage_channel.publish_attendance(
                bot, {"duty_date": date(2026, 11, 27), "duty_shift": "晚班"}, draft
            )
        begin.assert_called_once_with(None)
        delete_previous.assert_called_once_with(bot)
        bot.delete_message.assert_not_called()

    @patch.object(massage_channel, "_directory_markup", return_value=MagicMock())
    @patch.object(massage_channel, "directory_text", return_value="目录")
    @patch.object(massage_channel, "_edit_text")
    @patch.object(massage_channel, "_state_message_id", return_value=5019)
    def test_directory_edit_failure_never_creates_duplicate(self, state, edit, text, markup):
        edit.side_effect = telegram_error(400, "Bad Request: message to edit not found")
        bot = MagicMock()
        with self.assertRaises(ApiTelegramException):
            massage_channel.refresh_directory(bot)
        bot.send_message.assert_not_called()

    @patch.object(massage_channel, "get_conn")
    def test_initializing_tables_preserves_saved_directory(self, get_conn):
        cursor = get_conn.return_value.cursor.return_value.__enter__.return_value
        massage_channel.ensure_tables()
        statement = cursor.execute.call_args.args[0]
        self.assertIn("ON DUPLICATE KEY UPDATE channel_id=channel_id", statement)
        self.assertNotIn("msg_id=VALUES(msg_id)", statement)

    @patch.object(massage_channel, "schedule_directory_refresh")
    @patch.object(massage_channel, "_directory_markup", return_value=None)
    @patch.object(massage_channel, "_wait_for_edit_slot")
    @patch.object(massage_channel, "_begin_attendance_send")
    @patch.object(massage_channel, "_set_state_message_id")
    @patch.object(massage_channel, "_state_message_id")
    @patch.object(massage_channel, "get_conn")
    @patch.object(massage_channel, "_post_message_ids", return_value={})
    def test_attendance_sends_before_deleting_previous(
        self, posts, get_conn, state, set_state, begin, wait, markup, schedule
    ):
        get_conn.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value = []
        state.side_effect = [5000, None, 5000]
        bot = MagicMock()
        bot.send_message.return_value.message_id = 6000
        bot.delete_message.return_value = True
        draft = SimpleNamespace(chat=SimpleNamespace(id=-1002324026180), message_id=7000)

        result = massage_channel.publish_attendance(
            bot, {"duty_date": date(2026, 11, 30), "duty_shift": "晚班"}, draft
        )

        self.assertEqual(result, 6000)
        begin.assert_called_once_with(5000)
        set_state.assert_any_call("attendance", 6000)
        self.assertEqual(
            [call[0] for call in bot.method_calls],
            ["send_message", "delete_message", "delete_message"],
        )
        self.assertEqual(bot.delete_message.call_args_list[0].args, (-1002324026180, 5000))
        set_state.assert_any_call("attendance_previous", 0)

    @patch.object(massage_channel, "_set_state_message_id")
    @patch.object(massage_channel, "_wait_for_edit_slot")
    @patch.object(massage_channel, "_state_message_id", return_value=4991)
    def test_failed_previous_delete_is_retained(self, state, wait, set_state):
        bot = MagicMock()
        bot.delete_message.side_effect = telegram_error(403, "Forbidden")
        with self.assertRaises(ApiTelegramException):
            massage_channel._delete_previous_attendance(bot)
        set_state.assert_not_called()

    @patch.object(massage_channel, "_load_attendance_for_shift")
    @patch.object(massage_channel, "_state_message_id", return_value=6000)
    def test_scheduled_post_does_not_move_newer_attendance_again(self, state, load):
        key, token = "test-shift", object()
        massage_channel._attendance_timers[key] = (token, MagicMock())
        massage_channel._fire_photo_attendance_refresh(
            MagicMock(), key, token,
            datetime(2026, 11, 30, 18), datetime(2026, 12, 1, 6), "晚班", 5999
        )
        load.assert_not_called()

    @patch.object(massage_channel, "get_conn")
    def test_seed_existing_posts_does_not_send(self, get_conn):
        cur = get_conn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [{"id": 6}, {"id": 9}]

        massage_channel.seed_existing_posts([
            ("029", 4908), ("002", 4909),
        ])

        statements = [call.args[0] for call in cur.execute.call_args_list]
        self.assertTrue(any(
            "INSERT INTO massage_channel_posts" in query
            for query in statements
        ))
        self.assertFalse(hasattr(massage_channel, "send_message"))


if __name__ == "__main__":
    unittest.main()
