from datetime import date, datetime
from concurrent.futures import ThreadPoolExecutor
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid

import pymysql
import attendance_parser
import link_registry
import massage_channel
from db import get_conn
from telebot.apihelper import ApiTelegramException


def telegram_error(code, description):
    return ApiTelegramException("editMessageText", None, {
        "error_code": code, "description": description,
    })


class MassageChannelTests(unittest.TestCase):
    @patch.object(massage_channel, "current_shift_window", return_value=(
        datetime(2026, 12, 1, 6), datetime(2026, 12, 1, 18), "白班",
    ))
    @patch.object(massage_channel, "sync_staff_post")
    @patch("staff_archive.archive_massage_attendance_photo")
    @patch.object(massage_channel, "get_conn")
    def test_matched_photos_without_archive_create_one_fixed_post(
        self, get_conn, archive, sync_post, shift_window
    ):
        cur = get_conn.return_value.cursor.return_value.__enter__.return_value
        when = datetime(2026, 12, 1, 12)
        cur.fetchall.return_value = [
            {"technician_code": "118", "file_id": "file1", "channel_id": massage_channel.CHANNEL_ID,
             "msg_id": 501, "image_hash": None, "created_at": when},
            {"technician_code": "118", "file_id": "file2", "channel_id": massage_channel.CHANNEL_ID,
             "msg_id": 502, "image_hash": None, "created_at": when},
        ]
        archive.side_effect = [
            {"staff_id": 6, "created_post": True},
            {"staff_id": 6, "created_post": False},
        ]
        bot = MagicMock()
        self.assertEqual(massage_channel.sync_missing_staff_posts(bot, when), 1)
        sync_post.assert_called_once_with(bot, 6, "118", 501)

    @patch.object(massage_channel, "schedule_directory_refresh")
    @patch.object(massage_channel, "_staff_markup", return_value=None)
    @patch.object(massage_channel, "staff_caption", return_value="unchanged caption")
    @patch.object(massage_channel, "register_post", return_value=4908)
    @patch.object(massage_channel, "_wait_for_edit_slot")
    def test_unchanged_archive_caption_does_not_interrupt_photo_processing(
        self, wait, register, caption, markup, schedule
    ):
        bot = MagicMock()
        bot.edit_message_caption.side_effect = telegram_error(
            400, "Bad Request: message is not modified"
        )
        massage_channel.sync_staff_post(bot, 6, "029", 5156)
        bot.edit_message_caption.assert_called_once_with(
            "unchanged caption", int(massage_channel.CHANNEL_ID), 4908, reply_markup=None
        )
        register.assert_called_once_with(6, "029", 5156, preserve_existing=True)
        schedule.assert_called_once_with(bot)

    @patch.object(massage_channel, "_wait_for_edit_slot")
    def test_archive_caption_permission_error_is_not_treated_as_unchanged(self, wait):
        bot = MagicMock()
        bot.edit_message_caption.side_effect = telegram_error(
            403, "Forbidden: bot is not a member of the channel"
        )
        with self.assertRaises(ApiTelegramException):
            massage_channel._edit_caption(bot, 4908, "caption", None)
        bot.edit_message_caption.assert_called_once()

    @patch.object(massage_channel.time, "sleep")
    @patch.object(massage_channel, "_wait_for_edit_slot")
    def test_archive_caption_throttle_still_waits_before_retry(self, wait, sleep):
        bot = MagicMock()
        bot.edit_message_caption.side_effect = [
            telegram_error(429, "Too Many Requests: retry after 12"),
            True,
        ]
        with self.assertLogs(massage_channel.logger, level="WARNING"):
            self.assertTrue(massage_channel._edit_caption(bot, 4908, "caption", None))
        sleep.assert_called_once_with(13)
        self.assertEqual(bot.edit_message_caption.call_count, 2)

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
        cursor.fetchone.side_effect = [{"acquired": 1}, {
            "id": 15,
            "duty_date": date(2026, 11, 30),
            "duty_shift": "白班",
            "technician_codes": "021",
        }]

        attendance = massage_channel.record_photo_attendance_code(
            "029", datetime(2026, 11, 30, 12)
        )

        self.assertEqual(attendance["codes"], ["021", "029"])
        self.assertEqual(attendance["duty_date"], date(2026, 11, 30))
        update = cursor.execute.call_args_list[2]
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
        cursor.fetchone.side_effect = [{"acquired": 1}, None]

        attendance = massage_channel.record_photo_attendance_code(
            "029", datetime(2026, 11, 30, 20)
        )

        insert = cursor.execute.call_args_list[3]
        self.assertIn("INSERT INTO attendance_daily", insert.args[0])
        self.assertEqual(
            insert.args[1],
            (1, date(2026, 11, 30), "晚班", "029",
             datetime(2026, 11, 30, 20), "029", "029"),
        )
        self.assertEqual(attendance["codes"], ["029"])
        self.assertEqual(attendance["duty_date"], date(2026, 11, 30))
        service_cleanup = cursor.execute.call_args_list[2]
        self.assertIn("DELETE st", service_cleanup.args[0])
        self.assertEqual(service_cleanup.args[1], (1, date(2026, 11, 30)))
        self.assertIn("INSERT IGNORE INTO service_item_technicians",
                      cursor.execute.call_args_list[4].args[0])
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
            ["查看121详细档案", "西港导航"],
            ["昊天机器人", "联系昊天"],
            ["查车 / 查证件"],
        ])
        self.assertEqual(rows[-1][0]["url"], "https://t.me/haotianxp999888666")
        self.assertEqual(rows[0][0]["url"], "https://t.me/haotianzhaopian_bot?startapp=staff_1_61")
        self.assertEqual(rows[1][0]["url"], "https://t.me/haotianzhaopian_bot")

    def test_directory_and_attendance_buttons_use_venue_navigation(self):
        with patch.object(link_registry, "snapshot", return_value=link_registry.seed_map()):
            rows = massage_channel._directory_markup().to_dict()["inline_keyboard"]
        self.assertEqual([[button["text"] for button in row] for row in rows], [
            ["东南亚大事件", "西港外送", "福利专区"],
            ["导航首页", "昊天机器人", "联系昊天"],
            ["查车 / 查证件"],
        ])
        self.assertEqual(rows[-1][0]["url"], "https://t.me/haotianxp999888666")
        self.assertEqual(rows[0][1]["url"], "https://t.me/qihaogg01")
        self.assertEqual(rows[0][1]["style"], "success")

    @patch.object(massage_channel, "schedule_directory_refresh")
    @patch.object(massage_channel, "_staff_markup", return_value=MagicMock())
    @patch.object(massage_channel, "staff_caption", return_value="caption")
    @patch.object(massage_channel, "_edit_caption")
    @patch.object(massage_channel, "register_post", return_value=4908)
    def test_staff_post_updates_existing_caption_in_place(
        self, register, edit, caption, markup, schedule
    ):
        bot = MagicMock()

        massage_channel.sync_staff_post(bot, 6, "029", 4908)

        register.assert_called_once_with(6, "029", 4908, preserve_existing=True)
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
        cur.fetchone.side_effect = [{"Field": "attendance_origin"}, {"id": 6}, {"id": 9}]

        massage_channel.seed_existing_posts([
            ("029", 4908), ("002", 4909),
        ])

        statements = [call.args[0] for call in cur.execute.call_args_list]
        self.assertTrue(any(
            "INSERT IGNORE INTO massage_channel_posts" in query
            for query in statements
        ))
        self.assertFalse(hasattr(massage_channel, "send_message"))


class MassagePhotoProjectsIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = get_conn()
        cls.database = "test_massage_" + uuid.uuid4().hex[:16]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(host=cls.root.host, port=cls.root.port, user=cls.root.user,
                                   password=cls.root.password, database=cls.database, charset="utf8mb4",
                                   cursorclass=pymysql.cursors.DictCursor)
        cls.connect = staticmethod(connect)
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE attendance_daily (id BIGINT AUTO_INCREMENT PRIMARY KEY,"
                            " venue_id INT,duty_date DATE,duty_shift VARCHAR(16),technician_codes TEXT,"
                            " created_at DATETIME,attendance_origin VARCHAR(16) NOT NULL DEFAULT 'text',"
                            " UNIQUE KEY (venue_id,duty_date,duty_shift))")
                cur.execute("CREATE TABLE staff_members (id BIGINT PRIMARY KEY,venue_id INT,code VARCHAR(32),"
                            " active_from DATETIME,ended_at DATETIME,deleted_at DATETIME,blocked BOOLEAN,"
                            " price_tags_json JSON)")
                cur.execute("CREATE TABLE staff_slots (venue_id INT,code VARCHAR(32),staff_id BIGINT,"
                            " PRIMARY KEY (venue_id,code))")
                cur.execute("CREATE TABLE service_items (id INT PRIMARY KEY,venue_id INT,category VARCHAR(32),"
                            " category_name VARCHAR(32),name VARCHAR(64),price DECIMAL(10,2),"
                            " duration VARCHAR(32),sort_order INT)")
                cur.execute("CREATE TABLE service_item_technicians (service_item_id INT,duty_date DATE,"
                            " technician_code VARCHAR(32), UNIQUE KEY (service_item_id,duty_date,technician_code))")
                cur.execute("CREATE TABLE massage_channel_posts (staff_id BIGINT,code VARCHAR(32),"
                            " msg_id BIGINT,channel_id VARCHAR(32))")
                cur.execute("INSERT INTO staff_members VALUES"
                            " (1,1,'029','2020-01-01',NULL,NULL,0,'[\"service:small\"]'),"
                            " (2,1,'066','2020-01-01',NULL,NULL,0,'[\"service:medium\"]'),"
                            " (3,1,'077','2020-01-01',NULL,NULL,0,'[\"service:small\"]')")
                cur.execute("INSERT INTO staff_slots VALUES (1,'029',1),(1,'066',2),(1,'077',3)")
                cur.execute("INSERT INTO service_items VALUES"
                            " (1,1,'small','small','item 1',10,'60 min',1),"
                            " (2,1,'small','small','item 2',20,'60 min',2),"
                            " (3,1,'medium','medium','item 3',30,'60 min',3)")
                cur.execute("ALTER TABLE staff_members ADD COLUMN price_tags_at DATETIME NULL")
            conn.commit()
        cls.patcher = patch("massage_channel.get_conn", side_effect=connect)
        cls.patcher.start()
        cls.addClassCleanup(cls.patcher.stop)

    @classmethod
    def cleanup_database(cls):
        with cls.root.cursor() as cur:
            cur.execute(f"DROP DATABASE `{cls.database}`")
        cls.root.close()

    def test_concurrent_photo_and_draft_rosters_use_profile_categories(self):
        published = datetime(2026, 12, 1, 12)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda code: massage_channel.record_photo_attendance_code(code, published),
                          ("029", "066")))
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT attendance_origin,technician_codes FROM attendance_daily")
                row = cur.fetchone()
                self.assertEqual(row["attendance_origin"], "photo")
                self.assertEqual(set(row["technician_codes"].split(",")), {"029", "066"})
                cur.execute("SELECT service_item_id,technician_code FROM service_item_technicians")
                self.assertEqual({(r["service_item_id"], r["technician_code"]) for r in cur.fetchall()},
                                 {(1, "029"), (2, "029"), (3, "066")})
                cur.execute("UPDATE attendance_daily SET attendance_origin='text'")
            conn.commit()
        massage_channel.record_photo_attendance_code("077", published)
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS n FROM service_item_technicians WHERE technician_code='077'")
                self.assertEqual(cur.fetchone()["n"], 2)
        with patch("attendance_parser.get_db_connection", side_effect=self.connect):
            ok, _ = attendance_parser.save_daily_attendance(
                1, "2026年12月1日 早班出勤\n中项\n029")
        self.assertTrue(ok)
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT service_item_id,technician_code FROM service_item_technicians")
                self.assertEqual(
                    {(r["service_item_id"], r["technician_code"]) for r in cur.fetchall()},
                    {(1, "029"), (2, "029")},
                )

    def test_directory_and_default_profile_use_archive_after_daily_mappings_removed(self):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM service_item_technicians")
                cur.execute("INSERT INTO staff_members VALUES"
                            " (4,1,'088','2020-01-01',NULL,NULL,0,NULL,NULL)")
                cur.execute("INSERT INTO massage_channel_posts VALUES"
                            " (1,'029',100,%s),(2,'066',101,%s),(4,'088',102,%s)",
                            (massage_channel.CHANNEL_ID,) * 3)
            conn.commit()
        rows = massage_channel._directory_data()
        self.assertEqual({(r["code"], r["category"]) for r in rows},
                         {("029", "small"), ("066", "medium"), ("088", None)})
        self.assertEqual([r["name"] for r in massage_channel._staff_services(1)],
                         ["item 1", "item 2"])
        self.assertIsNone(massage_channel._staff_services(4)[0]["name"])
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO service_item_technicians VALUES (3,'2026-12-01','029')")
            conn.commit()
        self.assertEqual([r["name"] for r in massage_channel._staff_services(1, date(2026, 12, 1))],
                         ["item 3"])

    def test_draft_uses_archive_for_unclassified_codes_and_fills_pending_category(self):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO staff_members VALUES "
                    "(9,1,'099','2020-01-01',NULL,NULL,0,NULL,NULL)"
                )
                cur.execute("INSERT INTO staff_slots VALUES (1,'099',9)")
            conn.commit()
        with patch("attendance_parser.get_db_connection", side_effect=self.connect):
            ok, _ = attendance_parser.save_daily_attendance(
                1, "2026年12月2日 晚班出勤\n066\n中项\n029\n小项\n099"
            )
        self.assertTrue(ok)
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT service_item_id,technician_code FROM service_item_technicians "
                    "WHERE duty_date='2026-12-02'"
                )
                self.assertEqual(
                    {(r["service_item_id"], r["technician_code"]) for r in cur.fetchall()},
                    {(1, "099"), (2, "099"), (3, "066"), (1, "029"), (2, "029")},
                )
                cur.execute("SELECT price_tags_json FROM staff_members WHERE id=9")
                self.assertIn("service:small", cur.fetchone()["price_tags_json"])
                cur.execute("SELECT price_tags_json FROM staff_members WHERE id=1")
                self.assertIn("service:small", cur.fetchone()["price_tags_json"])


if __name__ == "__main__":
    unittest.main()
