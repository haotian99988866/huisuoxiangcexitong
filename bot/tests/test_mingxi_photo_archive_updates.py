from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import uuid

import pymysql
from telebot import apihelper

from db import get_conn
import mingxi_photo_archive_updates as updates


class MingxiPhotoArchiveQueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = get_conn()
        cls.database = "test_mingxi_archive_" + uuid.uuid4().hex[:16]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(host=cls.root.host, port=cls.root.port, user=cls.root.user,
                                   password=cls.root.password, database=cls.database,
                                   charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)

        cls.connect = staticmethod(connect)
        patcher = patch.object(updates, "get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        for query in (
            "CREATE TABLE technician_photos (id BIGINT,venue_id INT,channel_id VARCHAR(32),"
            "msg_id BIGINT,status VARCHAR(32),technician_code VARCHAR(32))",
            "CREATE TABLE staff_photo_sources (source_id BIGINT,staff_id BIGINT)",
            "CREATE TABLE staff_slots (venue_id INT,code VARCHAR(32),staff_id BIGINT)",
            "CREATE TABLE staff_members (id BIGINT,price_tags_json JSON,ended_at DATETIME,"
            "deleted_at DATETIME,blocked BOOLEAN)",
            "CREATE TABLE mingxi_shift_media (message_id BIGINT,status VARCHAR(16))",
        ):
            cls.sql(query)
        updates.ensure_tables()

    @classmethod
    def cleanup_database(cls):
        with cls.root.cursor() as cur:
            cur.execute(f"DROP DATABASE `{cls.database}`")
        cls.root.close()

    @classmethod
    def sql(cls, query, args=()):
        conn = cls.connect()
        try:
            with conn.cursor() as cur:
                cur.execute(query, args)
                result = cur.fetchall() if cur.description else []
            conn.commit()
            return result
        finally:
            conn.close()

    def setUp(self):
        for table in ("mingxi_photo_archive_updates", "technician_photos", "staff_photo_sources",
                      "staff_slots", "staff_members", "mingxi_shift_media"):
            self.sql(f"DELETE FROM {table}")
        self.sql("UPDATE mingxi_photo_archive_update_policy SET next_request_at=NULL")

    def message(self, ident, album=None):
        return SimpleNamespace(chat=SimpleNamespace(id=int(updates.MINGXI_CHANNEL_ID)),
                               message_id=ident, media_group_id=album)

    def test_waits_for_confirmed_match_and_staff_source(self):
        updates.enqueue(self.message(101), {"status": "pending_review"})
        self.sql("UPDATE mingxi_photo_archive_updates SET due_at=UTC_TIMESTAMP()")
        self.sql("INSERT INTO technician_photos VALUES(1,2,%s,101,'pending_review',NULL)",
                 (updates.MINGXI_CHANNEL_ID,))
        self.assertIsNone(updates.claim())
        self.sql("UPDATE technician_photos SET status='matched',technician_code='03'")
        self.sql("INSERT INTO staff_slots VALUES(2,'03',5)")
        self.sql("INSERT INTO staff_members VALUES(5,'[\"board:日韩牌\"]',NULL,NULL,0)")
        self.sql("INSERT INTO mingxi_shift_media VALUES(101,'retained')")
        self.assertIsNone(updates.claim())
        self.sql("INSERT INTO staff_photo_sources VALUES(1,5)")
        row = updates.claim()
        self.assertEqual((row["msg_id"], row["code"], row["staff_id"]), (101, "03", 5))
        self.assertIsNone(updates.claim())

    def test_media_group_is_reviewed_without_being_sent(self):
        updates.enqueue(self.message(102, "album"), {"status": "matched"})
        row = self.sql("SELECT status,error FROM mingxi_photo_archive_updates WHERE message_id=102")[0]
        self.assertEqual(row["status"], "review")
        self.assertIsNone(updates.claim())

    def test_delivery_records_success_or_manual_review(self):
        row = {"msg_id": 103}
        updates.enqueue(self.message(103), {"status": "matched"})
        with patch.object(updates.mingxi_update_archive, "main_async", new_callable=AsyncMock) as run:
            run.return_value = []
            updates.deliver(Mock(), row)
        self.assertEqual(self.sql("SELECT status FROM mingxi_photo_archive_updates")[0]["status"], "sent")
        with patch.object(updates.mingxi_update_archive, "main_async", new_callable=AsyncMock) as run:
            run.return_value = [103]
            updates.deliver(Mock(), row)
        self.assertEqual(self.sql("SELECT status FROM mingxi_photo_archive_updates")[0]["status"], "review")

    def test_rate_limit_is_persisted_before_retry(self):
        updates.enqueue(self.message(104), {"status": "matched"})
        error = apihelper.ApiTelegramException(
            "editMessageCaption", None,
            {"error_code": 429, "description": "limited", "parameters": {"retry_after": 60}},
        )
        with patch.object(updates.mingxi_update_archive, "main_async", new_callable=AsyncMock) as run:
            run.side_effect = error
            updates.deliver(Mock(), {"msg_id": 104})
        row = self.sql("""SELECT q.status, TIMESTAMPDIFF(SECOND,UTC_TIMESTAMP(),q.due_at) AS wait,
            TIMESTAMPDIFF(SECOND,UTC_TIMESTAMP(),p.next_request_at) AS global_wait
            FROM mingxi_photo_archive_updates q JOIN mingxi_photo_archive_update_policy p ON p.id=1""")[0]
        self.assertEqual(row["status"], "queued")
        self.assertGreaterEqual(row["wait"], 59)
        self.assertGreaterEqual(row["global_wait"], 59)


if __name__ == "__main__":
    unittest.main()
