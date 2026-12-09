from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

import pymysql
import requests
from telebot import apihelper

from db import get_conn
import mingxi_shift_cleanup as cleanup
import mingxi_channel_album
import technician_photo_ocr


class MingxiShiftCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = get_conn()
        cls.database = "test_mingxi_cleanup_" + uuid.uuid4().hex[:16]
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
        patcher = patch.object(mingxi_channel_album, "get_conn", side_effect=connect)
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
                        file_id VARCHAR(255))"""
                )
                cur.execute("CREATE TABLE venue_photos (channel_id VARCHAR(32), msg_id BIGINT)")
                cur.execute(
                    """CREATE TABLE attendance_daily (
                        id BIGINT PRIMARY KEY, venue_id INT, duty_date DATE,
                        duty_shift VARCHAR(16), technician_codes TEXT,
                        created_at DATETIME, attendance_origin VARCHAR(16) DEFAULT 'text')"""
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
                    """CREATE TABLE staff_photo_sources (
                        source_id BIGINT PRIMARY KEY, staff_id BIGINT, photo_id BIGINT)"""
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
            "mingxi_shift_media",
            "technician_photos",
            "venue_photos",
            "attendance_daily",
            "attendance_groups",
            "staff_rosters",
            "service_items",
            "service_item_technicians",
            "staff_photos",
            "staff_photo_sources",
            "mingxi_channel_album",
        ):
            self.sql(f"DELETE FROM {table}")
        self.sql("UPDATE mingxi_shift_cleanup_policy SET next_request_at=NULL")

    def seed_photo(self, photo_id, message_id, when, status="matched"):
        self.sql(
            """INSERT INTO technician_photos
                (id,venue_id,channel_id,msg_id,created_at,status,file_id)
                VALUES(%s,2,%s,%s,%s,%s,%s)""",
            (
                photo_id,
                cleanup.MINGXI_CHANNEL_ID,
                message_id,
                when,
                status,
                f"file-{photo_id}",
            ),
        )

    def test_rollover_keeps_only_current_shift_attendance_and_queues_previous_photos(self):
        self.sql(
            """INSERT INTO attendance_daily (id,venue_id,duty_date,duty_shift,technician_codes,created_at) VALUES
                (1,2,'2026-11-23','晚班','101','2026-11-23 18:05:00'),
                (2,2,'2026-11-24','白班','202','2026-11-24 06:05:00')"""
        )
        self.sql(
            """INSERT INTO attendance_groups
                (venue_id,duty_date,group_type,group_name,technician_codes,sort_order)
                VALUES
                (2,'2026-11-23','roster','9号牌','101',0),
                (2,'2026-11-24','roster','8号牌','202',0),
                (2,'2026-11-24','service','三通','202',1)"""
        )
        self.sql("INSERT INTO staff_rosters VALUES(1,2,'2026-11-23','晚班','[]','old','2026-11-23 18:05:00')")
        self.sql("INSERT INTO staff_rosters VALUES(2,2,'2026-11-24','白班','[]','current','2026-11-24 06:05:00')")
        self.sql("INSERT INTO service_items VALUES(1,2,'三通')")
        self.sql(
            """INSERT INTO service_item_technicians VALUES
                (1,'2026-11-23','101'),(1,'2026-11-24','202')"""
        )
        self.seed_photo(101, 501, datetime(2026, 11, 23, 20))
        self.seed_photo(102, 502, datetime(2026, 11, 23, 21), "pending_review")
        self.seed_photo(103, 503, datetime(2026, 11, 23, 5))
        self.seed_photo(104, 504, datetime(2026, 11, 24, 6, 3))
        cleanup.ensure_tables()

        queued = cleanup.start_current_shift(
            datetime(2026, 11, 24, 6, 5),
            now=datetime(2026, 11, 24, 6, 10),
        )

        self.assertTrue(queued)
        self.assertEqual(
            self.sql("SELECT id FROM attendance_daily WHERE venue_id=2"),
            [{"id": 2}],
        )
        self.assertEqual(
            self.sql("SELECT source_id FROM staff_rosters WHERE venue_id=2"),
            [{"source_id": 2}],
        )
        self.assertEqual(
            self.sql("SELECT DISTINCT duty_date FROM attendance_groups WHERE venue_id=2"),
            [{"duty_date": datetime(2026, 11, 24).date()}],
        )
        self.assertEqual(
            self.sql("SELECT duty_date FROM service_item_technicians"),
            [{"duty_date": datetime(2026, 11, 24).date()}],
        )
        self.assertEqual(
            {row["message_id"]: row["status"] for row in self.sql(
                "SELECT message_id,status FROM mingxi_shift_media"
            )},
            {501: "queued", 502: "queued", 503: "retained", 504: "retained"},
        )

    def test_recent_old_date_roster_never_replaces_current_overnight_roster(self):
        self.sql(
            """INSERT INTO attendance_daily (id,venue_id,duty_date,duty_shift,technician_codes,created_at) VALUES
                (1,2,'2026-12-09','晚班','7777,989','2026-12-09 21:16:00'),
                (2,2,'2026-12-08','晚班','608','2026-12-09 21:18:00')"""
        )
        self.sql("INSERT INTO staff_rosters VALUES(1,2,'2026-12-09','晚班','[]','current','2026-12-09 21:16:00')")
        cleanup.start_current_shift(
            datetime(2026, 12, 9, 21, 19), now=datetime(2026, 12, 10, 3)
        )
        self.assertEqual(self.sql("SELECT id,technician_codes FROM attendance_daily WHERE venue_id=2"),
                         [{"id": 1, "technician_codes": "7777,989"}])
        self.assertEqual(self.sql("SELECT source_id FROM staff_rosters WHERE venue_id=2"),
                         [{"source_id": 1}])

    def test_wrong_shift_roster_does_not_trigger_cleanup(self):
        self.sql(
            """INSERT INTO attendance_daily (id,venue_id,duty_date,duty_shift,technician_codes,created_at) VALUES
                (1,2,'2026-12-09','白班','101','2026-12-09 21:18:00')"""
        )
        self.seed_photo(101, 501, datetime(2026, 12, 9, 9))
        cleanup.ensure_tables()
        self.assertFalse(cleanup.start_current_shift(
            datetime(2026, 12, 9, 21, 19), now=datetime(2026, 12, 10, 3)
        ))
        self.assertEqual(self.sql("SELECT id FROM attendance_daily"), [{"id": 1}])
        self.assertEqual(self.sql("SELECT status FROM mingxi_shift_media WHERE message_id=501"),
                         [{"status": "retained"}])

    def test_photo_ignores_old_roster_saved_during_current_shift(self):
        self.sql(
            """INSERT INTO attendance_daily (id,venue_id,duty_date,duty_shift,technician_codes,created_at)
               VALUES(1,2,'2026-12-08','晚班','608','2026-12-09 21:18:00')"""
        )
        save_conn = Mock()
        save_cursor = Mock()
        save_cursor.lastrowid = 42
        save_conn.cursor.return_value = save_cursor
        with patch.object(technician_photo_ocr, "get_conn", side_effect=[self.connect(), save_conn]), \
                patch.object(technician_photo_ocr, "compute_hash", return_value="hash"):
            result = technician_photo_ocr.save_technician_photo(
                2, cleanup.MINGXI_CHANNEL_ID, 123, "file", b"image",
                datetime(2026, 12, 10).date(), published_at=datetime(2026, 12, 10, 1),
                detections=[(None, "工号：7777", 0.95)],
            )
        self.assertEqual(result["duty_date"], datetime(2026, 12, 9).date())
        self.assertEqual(result["technician_code"], "7777")

    def test_photo_deletion_cleans_only_orphaned_archive_photo_and_index(self):
        old = datetime(2026, 11, 23, 20)
        self.seed_photo(201, 501, old)
        self.seed_photo(202, 502, datetime(2026, 11, 23, 21))
        self.seed_photo(203, 501, old)
        self.sql(
            """INSERT INTO mingxi_shift_media
                VALUES(501,%s,%s,'queued',NULL)""",
            (old, datetime(2026, 11, 23, 18)),
        )
        self.sql("INSERT INTO staff_photos VALUES(10,1,'shared',NULL,%s,501,%s,%s,'photo')",
                 (cleanup.MINGXI_CHANNEL_ID, old, old))
        self.sql("INSERT INTO staff_photos VALUES(11,1,'orphan',NULL,%s,501,%s,%s,'photo')",
                 (cleanup.MINGXI_CHANNEL_ID, old, old))
        self.sql("INSERT INTO staff_photo_sources VALUES(201,1,10)")
        self.sql("INSERT INTO staff_photo_sources VALUES(202,1,10)")
        self.sql("INSERT INTO staff_photo_sources VALUES(203,1,11)")
        self.sql(
            "INSERT INTO mingxi_channel_album(channel_id,code,msg_id) VALUES(%s,'101',501)",
            (cleanup.MINGXI_CHANNEL_ID,),
        )
        bot = Mock()
        bot.delete_message.return_value = True

        with patch(
            "mingxi_complete_attendance.schedule_hub_refresh_after_album"
        ) as refresh:
            self.assertTrue(cleanup.run_once(bot))

        bot.delete_message.assert_called_once_with(
            int(cleanup.MINGXI_CHANNEL_ID), 501, timeout=20
        )
        self.assertEqual(self.sql("SELECT id FROM technician_photos WHERE id=201"), [])
        self.assertEqual(self.sql("SELECT id FROM technician_photos WHERE id=202"), [{"id": 202}])
        self.assertEqual(self.sql("SELECT id FROM staff_photos"), [{"id": 10}])
        self.assertEqual(self.sql("SELECT msg_id FROM staff_photos WHERE id=10"), [{"msg_id": 502}])
        self.assertEqual(
            self.sql("SELECT last_seen FROM staff_photos WHERE id=10"),
            [{"last_seen": datetime(2026, 11, 23, 21)}],
        )
        self.assertEqual(self.sql("SELECT source_id FROM staff_photo_sources"), [{"source_id": 202}])
        self.assertEqual(self.sql("SELECT code FROM mingxi_channel_album"), [])
        self.assertEqual(
            self.sql("SELECT status FROM mingxi_shift_media WHERE message_id=501"),
            [{"status": "deleted"}],
        )
        refresh.assert_called_once()

    def test_photo_tracking_records_unmatched_current_shift_posts(self):
        when = datetime(2026, 11, 24, 6, 15)
        message = SimpleNamespace(
            chat=SimpleNamespace(id=int(cleanup.MINGXI_CHANNEL_ID)),
            message_id=700,
            date=when.timestamp(),
            photo=[object()],
        )

        self.assertTrue(cleanup.record_photo(message))
        self.assertEqual(
            self.sql(
                "SELECT status,shift_start FROM mingxi_shift_media WHERE message_id=700"
            ),
            [{"status": "retained", "shift_start": datetime(2026, 11, 24, 6)}],
        )

    def test_rate_limit_wait_is_persisted_and_network_timeout_keeps_queue(self):
        old = datetime(2026, 11, 23, 20)
        self.sql(
            """INSERT INTO mingxi_shift_media
                VALUES(501,%s,%s,'queued',NULL)""",
            (old, datetime(2026, 11, 23, 18)),
        )
        bot = Mock()
        bot.delete_message.side_effect = apihelper.ApiTelegramException(
            "deleteMessage",
            None,
            {
                "error_code": 429,
                "description": "limited",
                "parameters": {"retry_after": 60},
            },
        )

        self.assertTrue(cleanup.run_once(bot))
        cleanup.run_once(bot)
        bot.delete_message.assert_called_once()
        self.assertEqual(
            self.sql("SELECT status FROM mingxi_shift_media WHERE message_id=501"),
            [{"status": "queued"}],
        )

        self.sql("UPDATE mingxi_shift_cleanup_policy SET next_request_at=NULL")
        bot.delete_message.side_effect = requests.Timeout("unknown")
        with self.assertLogs(cleanup.logger, level="ERROR"):
            self.assertTrue(cleanup.run_once(bot))
        self.assertEqual(
            self.sql("SELECT status FROM mingxi_shift_media WHERE message_id=501"),
            [{"status": "queued"}],
        )
