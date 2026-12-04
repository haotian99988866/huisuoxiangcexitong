from datetime import datetime
import unittest
from unittest.mock import Mock, patch
import uuid

import pymysql

from db import get_conn
import massage_channel
import massage_shift_cleanup as cleanup


class MassageShiftCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = get_conn()
        cls.database = "test_massage_cleanup_" + uuid.uuid4().hex[:16]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(
                host=cls.root.host,
                port=cls.root.port,
                user=cls.root.user,
                password=cls.root.password,
                database=cls.database,
                charset="utf8mb4",
                cursorclass=pymysql.cursors.DictCursor,
            )

        cls.connect = staticmethod(connect)
        patcher = patch.object(cleanup, "get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        patcher = patch.object(massage_channel, "get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        for name in ("LOCK_NAME", "ARCHIVE_LOCK_NAME"):
            patcher = patch.object(cleanup, name, "test_" + uuid.uuid4().hex[:20])
            patcher.start()
            cls.addClassCleanup(patcher.stop)

        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """CREATE TABLE technician_photos (
                        id BIGINT PRIMARY KEY, venue_id INT, channel_id VARCHAR(32),
                        msg_id BIGINT, created_at DATETIME, status VARCHAR(32),
                        file_id VARCHAR(255), technician_code VARCHAR(32))"""
                )
                cur.execute("CREATE TABLE venue_photos (channel_id VARCHAR(32), msg_id BIGINT)")
                cur.execute(
                    """CREATE TABLE attendance_daily (
                        id BIGINT PRIMARY KEY, venue_id INT, duty_date DATE,
                        duty_shift VARCHAR(16), technician_codes TEXT,
                        created_at DATETIME)"""
                )
                cur.execute(
                    """CREATE TABLE attendance_groups (
                        id BIGINT AUTO_INCREMENT PRIMARY KEY, venue_id INT,
                        duty_date DATE, group_type VARCHAR(16), group_name VARCHAR(64),
                        technician_codes TEXT, sort_order INT)"""
                )
                cur.execute(
                    """CREATE TABLE staff_rosters (
                        source_id BIGINT PRIMARY KEY, venue_id INT, duty_date DATE,
                        shift VARCHAR(16), members_json JSON, fingerprint CHAR(64),
                        published_at DATETIME)"""
                )
                cur.execute(
                    """CREATE TABLE service_items (
                        id BIGINT PRIMARY KEY, venue_id INT, category VARCHAR(64))"""
                )
                cur.execute(
                    """CREATE TABLE service_item_technicians (
                        service_item_id BIGINT, duty_date DATE, technician_code VARCHAR(32))"""
                )
                cur.execute(
                    """CREATE TABLE staff_photos (
                        id BIGINT PRIMARY KEY, staff_id BIGINT, file_id VARCHAR(255),
                        image_hash CHAR(16), channel_id VARCHAR(32), msg_id BIGINT,
                        first_seen DATETIME, last_seen DATETIME, media_type VARCHAR(16))"""
                )
                cur.execute(
                    """CREATE TABLE staff_members (
                        id BIGINT PRIMARY KEY,venue_id INT,code VARCHAR(32),
                        ended_at DATETIME,deleted_at DATETIME,last_seen DATETIME)"""
                )
                cur.execute(
                    """CREATE TABLE staff_photo_sources (
                        source_id BIGINT PRIMARY KEY, staff_id BIGINT, photo_id BIGINT)"""
                )
                cur.execute(
                    """CREATE TABLE staff_slots (
                        venue_id INT, code VARCHAR(32), staff_id BIGINT,
                        PRIMARY KEY(venue_id,code))"""
                )
            conn.commit()
        finally:
            conn.close()
        cleanup.ensure_tables()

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
                rows = list(cur.fetchall()) if cur.description else []
            conn.commit()
            return rows
        finally:
            conn.close()

    def setUp(self):
        for table in (
            "massage_shift_media",
            "technician_photos",
            "venue_photos",
            "attendance_daily",
            "attendance_groups",
            "staff_rosters",
            "service_items",
            "service_item_technicians",
            "staff_photos",
            "staff_members",
            "staff_photo_sources",
            "staff_slots",
            "massage_channel_posts",
            "massage_channel_state",
        ):
            self.sql(f"DELETE FROM {table}")
        self.sql("UPDATE massage_shift_cleanup_policy SET next_request_at=NULL")

    def seed_photo(self, photo_id, message_id, when, status="matched"):
        self.sql(
            """INSERT INTO technician_photos
                (id,venue_id,channel_id,msg_id,created_at,status,file_id,technician_code)
                VALUES(%s,1,%s,%s,%s,%s,%s,'029')""",
            (
                photo_id,
                massage_channel.CHANNEL_ID,
                message_id,
                when,
                status,
                f"file-{photo_id}",
            ),
        )

    def test_rollover_keeps_current_attendance_and_queues_all_older_photos(self):
        self.sql(
            """INSERT INTO attendance_daily
                (id,venue_id,duty_date,duty_shift,technician_codes,created_at) VALUES
                (1,1,'2026-11-29','晚班','101','2026-11-29 18:05:00'),
                (2,1,'2026-11-30','白班','202','2026-11-30 06:05:00')"""
        )
        self.sql("INSERT INTO staff_rosters VALUES(1,1,'2026-11-29','晚班','[]','old','2026-11-29 18:05:00')")
        self.sql("INSERT INTO staff_rosters VALUES(2,1,'2026-11-30','白班','[]','current','2026-11-30 06:05:00')")
        self.sql("INSERT INTO service_items VALUES(1,1,'small')")
        self.sql(
            """INSERT INTO service_item_technicians VALUES
                (1,'2026-11-29','101'),(1,'2026-11-30','202')"""
        )
        self.seed_photo(101, 501, datetime(2026, 11, 29, 20))
        self.seed_photo(102, 502, datetime(2026, 11, 29, 21), "pending_review")
        self.seed_photo(103, 503, datetime(2026, 11, 29, 5))
        self.seed_photo(104, 504, datetime(2026, 11, 30, 6, 3))
        cleanup.ensure_tables()

        queued = cleanup.start_current_shift(
            datetime(2026, 11, 30, 6, 5),
            now=datetime(2026, 11, 30, 6, 10),
        )

        self.assertTrue(queued)
        self.assertEqual(
            self.sql("SELECT id FROM attendance_daily WHERE venue_id=1"),
            [{"id": 2}],
        )
        self.assertEqual(
            self.sql("SELECT source_id FROM staff_rosters WHERE venue_id=1"),
            [{"source_id": 2}],
        )
        self.assertEqual(
            self.sql("SELECT duty_date FROM service_item_technicians"),
            [{"duty_date": datetime(2026, 11, 30).date()}],
        )
        self.assertEqual(
            {row["message_id"]: row["status"] for row in self.sql(
                "SELECT message_id,status FROM massage_shift_media"
            )},
            {501: "queued", 502: "queued", 503: "queued", 504: "retained"},
        )
        self.assertFalse(cleanup.start_current_shift(
            datetime(2026, 11, 30, 6, 5),
            now=datetime(2026, 11, 30, 6, 10),
        ))

    def test_refresh_waits_for_all_older_shift_queues(self):
        self.sql(
            """INSERT INTO massage_shift_media
                (message_id,published_at,shift_start,status) VALUES
                (501,'2026-11-28 20:00:00','2026-11-28 18:00:00','queued'),
                (502,'2026-11-29 20:00:00','2026-11-29 18:00:00','queued')"""
        )
        with patch.object(massage_channel, "schedule_photo_attendance_refresh") as refresh:
            cleanup._schedule_refresh_if_done(Mock())
            refresh.assert_not_called()
            self.sql("UPDATE massage_shift_media SET status='protected' WHERE message_id=501")
            cleanup._schedule_refresh_if_done(Mock())
            refresh.assert_not_called()
            self.sql("UPDATE massage_shift_media SET status='deleted' WHERE message_id=502")
            cleanup._schedule_refresh_if_done(Mock())
            refresh.assert_called_once()

    @patch.object(cleanup, "sync_staff_archive")
    def test_archive_photo_is_protected_without_repost_or_deletion(self, sync_archive):
        old = datetime(2026, 11, 29, 20)
        self.seed_photo(101, 501, old)
        self.sql(
            """INSERT INTO staff_photos VALUES
                (10,7,'file-101',NULL,%s,501,%s,%s,'photo')""",
            (massage_channel.CHANNEL_ID, old, old),
        )
        self.sql("INSERT INTO staff_photo_sources VALUES(101,7,10)")
        self.sql(
            """INSERT INTO massage_channel_posts(staff_id,channel_id,code,msg_id)
                VALUES(7,%s,'029',501)""",
            (massage_channel.CHANNEL_ID,),
        )
        self.sql(
            """INSERT INTO massage_shift_media
                (message_id,published_at,shift_start,status)
                VALUES(501,%s,%s,'queued')""",
            (old, datetime(2026, 11, 29, 18)),
        )
        bot = Mock()
        with patch.object(massage_channel, "schedule_photo_attendance_refresh"):
            self.assertFalse(cleanup.run_once(bot))
        bot.send_photo.assert_not_called()
        bot.delete_message.assert_not_called()
        self.assertEqual(
            self.sql("SELECT id FROM technician_photos WHERE id=101"),
            [{"id": 101}],
        )
        self.assertEqual(
            self.sql("SELECT id,msg_id FROM staff_photos WHERE id=10"),
            [{"id": 10, "msg_id": 501}],
        )
        self.assertEqual(self.sql("SELECT source_id FROM staff_photo_sources"), [{"source_id": 101}])
        self.assertEqual(
            self.sql("SELECT msg_id FROM massage_channel_posts WHERE staff_id=7"),
            [{"msg_id": 501}],
        )
        self.assertEqual(
            self.sql("SELECT status FROM massage_shift_media WHERE message_id=501"),
            [{"status": "protected"}],
        )
        sync_archive.assert_not_called()

    @patch.object(cleanup, "sync_staff_archive")
    def test_new_duty_photo_updates_fixed_archive_and_is_still_cleaned(self, sync_archive):
        old = datetime(2026, 11, 29, 20)
        self.seed_photo(101, 501, old)
        self.sql(
            """INSERT INTO massage_channel_posts(staff_id,channel_id,code,msg_id)
                VALUES(7,%s,'029',401)""",
            (massage_channel.CHANNEL_ID,),
        )
        self.sql("INSERT INTO staff_slots VALUES(1,'029',7)")
        self.sql(
            """INSERT INTO massage_shift_media
                (message_id,published_at,shift_start,status)
                VALUES(501,%s,%s,'queued')""",
            (old, datetime(2026, 11, 29, 18)),
        )
        bot = Mock()
        bot.delete_message.return_value = True
        with (
            patch.object(massage_channel, "staff_caption", return_value="caption"),
            patch.object(massage_channel, "_staff_markup", return_value=None),
            patch.object(massage_channel, "_edit_caption") as edit,
            patch.object(massage_channel, "schedule_directory_refresh"),
            patch.object(massage_channel, "schedule_photo_attendance_refresh"),
        ):
            massage_channel.sync_staff_post(bot, 7, "029", 501)
            edit.assert_called_once_with(bot, 401, "caption", None)
            self.assertTrue(cleanup.run_once(bot))
        bot.send_photo.assert_not_called()
        bot.delete_message.assert_called_once_with(int(massage_channel.CHANNEL_ID), 501, timeout=20)
        self.assertEqual(
            self.sql("SELECT msg_id FROM massage_channel_posts WHERE staff_id=7"),
            [{"msg_id": 401}],
        )
        self.assertEqual(
            self.sql("SELECT status FROM massage_shift_media WHERE message_id=501"),
            [{"status": "deleted"}],
        )
        sync_archive.assert_called_once()

    def test_first_photo_creates_fixed_archive_and_later_photo_does_not_move_it(self):
        bot = Mock()
        with (
            patch.object(massage_channel, "staff_caption", return_value="caption"),
            patch.object(massage_channel, "_staff_markup", return_value=None),
            patch.object(massage_channel, "_edit_caption") as edit,
            patch.object(massage_channel, "schedule_directory_refresh"),
        ):
            massage_channel.sync_staff_post(bot, 7, "029", 501)
            massage_channel.sync_staff_post(bot, 7, "029", 502)
        self.assertEqual([call.args[1] for call in edit.call_args_list], [501, 501])
        self.assertEqual(
            self.sql("SELECT staff_id,msg_id FROM massage_channel_posts"),
            [{"staff_id": 7, "msg_id": 501}],
        )
        bot.send_photo.assert_not_called()

    def test_startup_seed_preserves_current_archive_and_only_adds_missing_posts(self):
        self.sql(
            "INSERT INTO staff_members VALUES"
            "(7,1,'029',NULL,NULL,'2026-11-29'),(8,1,'066',NULL,NULL,'2026-11-29')"
        )
        self.sql(
            "INSERT INTO massage_channel_posts(staff_id,channel_id,code,msg_id) VALUES(7,%s,'029',601)",
            (massage_channel.CHANNEL_ID,),
        )
        massage_channel.seed_existing_posts([("029", 501), ("066", 502)])
        self.assertEqual(
            self.sql("SELECT staff_id,msg_id FROM massage_channel_posts ORDER BY staff_id"),
            [{"staff_id": 7, "msg_id": 601}, {"staff_id": 8, "msg_id": 502}],
        )

    def test_directory_message_is_protected(self):
        old = datetime(2026, 11, 29, 20)
        self.sql(
            "INSERT INTO massage_channel_state(channel_id,state_key,msg_id) VALUES(%s,'directory',501)",
            (massage_channel.CHANNEL_ID,),
        )
        self.sql(
            """INSERT INTO massage_shift_media(message_id,published_at,shift_start,status)
                VALUES(501,%s,%s,'queued')""",
            (old, datetime(2026, 11, 29, 18)),
        )
        bot = Mock()
        with patch.object(massage_channel, "schedule_photo_attendance_refresh"):
            self.assertFalse(cleanup.run_once(bot))
        bot.send_photo.assert_not_called()
        bot.delete_message.assert_not_called()
        self.assertEqual(self.sql("SELECT status FROM massage_shift_media"), [{"status": "protected"}])

    @patch.object(cleanup, "sync_staff_archive")
    def test_confirmed_legacy_repost_finishes_without_another_repost(self, sync_archive):
        old = datetime(2026, 11, 29, 20)
        self.seed_photo(101, 501, old)
        self.sql(
            """INSERT INTO massage_channel_posts(staff_id,channel_id,code,msg_id)
                VALUES(7,%s,'029',601)""",
            (massage_channel.CHANNEL_ID,),
        )
        self.sql(
            """INSERT INTO massage_shift_media
                (message_id,published_at,shift_start,status,replacement_message_id)
                VALUES(501,%s,%s,'reposted',601)""",
            (old, datetime(2026, 11, 29, 18)),
        )
        bot = Mock()
        bot.delete_message.return_value = True
        with (
            patch.object(massage_channel, "refresh_directory"),
            patch.object(massage_channel, "schedule_photo_attendance_refresh"),
        ):
            self.assertTrue(cleanup.run_once(bot))
            self.sql("UPDATE massage_shift_cleanup_policy SET next_request_at=NULL")
            self.assertTrue(cleanup.run_once(bot))
        bot.send_photo.assert_not_called()
        bot.delete_message.assert_called_once_with(int(massage_channel.CHANNEL_ID), 501, timeout=20)
        self.assertEqual(self.sql("SELECT msg_id FROM massage_channel_posts"), [{"msg_id": 601}])
        self.assertEqual(self.sql("SELECT status FROM massage_shift_media"), [{"status": "deleted"}])

    @patch.object(cleanup, "sync_staff_archive")
    def test_unmatched_previous_photo_is_held_until_archived(self, sync_archive):
        old = datetime(2026, 11, 29, 20)
        self.seed_photo(101, 501, old, "pending_review")
        self.sql(
            """INSERT INTO massage_shift_media
                (message_id,published_at,shift_start,status)
                VALUES(501,%s,%s,'queued')""",
            (old, datetime(2026, 11, 29, 18)),
        )
        bot = Mock()
        bot.delete_message.return_value = True

        with patch.object(massage_channel, "schedule_photo_attendance_refresh"):
            self.assertFalse(cleanup.run_once(bot))

        bot.send_photo.assert_not_called()
        bot.delete_message.assert_not_called()
        self.assertEqual(self.sql("SELECT id FROM technician_photos"), [{"id": 101}])
        self.assertEqual(
            self.sql("SELECT status FROM massage_shift_media WHERE message_id=501"),
            [{"status": "review_required"}],
        )
        sync_archive.assert_not_called()
        self.sql("UPDATE technician_photos SET status='matched' WHERE id=101")
        self.sql("INSERT INTO staff_slots VALUES(1,'029',7)")
        self.sql(
            "INSERT INTO massage_channel_posts(staff_id,channel_id,code,msg_id) VALUES(7,%s,'029',401)",
            (massage_channel.CHANNEL_ID,),
        )
        with patch.object(massage_channel, "schedule_photo_attendance_refresh"):
            self.assertTrue(cleanup.run_once(bot))
        bot.delete_message.assert_called_once_with(int(massage_channel.CHANNEL_ID), 501, timeout=20)


if __name__ == "__main__":
    unittest.main()
