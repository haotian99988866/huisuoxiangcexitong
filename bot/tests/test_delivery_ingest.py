import ast
from datetime import datetime, timedelta
import os
from pathlib import Path
import unittest
from unittest.mock import patch
import uuid
import pymysql

import db
import delivery_ingest as ingest
import delivery_staff
from delivery_posts import build_delivery_posts, public_person_media, attendance_publication


@unittest.skipUnless(os.getenv("DELIVERY_MYSQL_TEST") == "1", "Requires opt-in isolated MySQL schema")
class DeliveryIngestMySQLTests(unittest.TestCase):
    tables = ("delivery_media", "delivery_people", "delivery_people_state", "delivery_person_audit",
              "delivery_person_notes", "delivery_person_attachments", "crm_consumptions",
              "delivery_customer_subscriptions")

    @classmethod
    def setUpClass(cls):
        cls.schema = "delivery_ingest_test_" + uuid.uuid4().hex[:16]
        cls.admin = db.get_conn()
        try:
            with cls.admin.cursor() as cur:
                cur.execute(f"CREATE DATABASE `{cls.schema}`")
                for table in cls.tables:
                    cur.execute(f"CREATE TABLE `{cls.schema}`.`{table}` LIKE `venue_db`.`{table}`")
                cur.execute(f"CREATE TABLE `{cls.schema}`.venues (id INT PRIMARY KEY)")
            cls.admin.commit()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            if not cls.schema.startswith("delivery_ingest_test_") or len(cls.schema) != 37:
                raise RuntimeError("Unexpected isolated schema name")
            with cls.admin.cursor() as cur:
                cur.execute(f"DROP DATABASE `{cls.schema}`")
        finally:
            cls.admin.close()

    def connection(self):
        conn = db.get_conn()
        conn.select_db(self.schema)
        return conn

    def setUp(self):
        self.patch_ingest = patch.object(ingest, "get_conn", side_effect=self.connection)
        self.patch_staff = patch.object(delivery_staff, "get_conn", side_effect=self.connection)
        self.patch_ingest.start()
        self.patch_staff.start()
        self.addCleanup(self.patch_ingest.stop)
        self.addCleanup(self.patch_staff.stop)
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                ingest.ensure_tables(cur)
                for table in (*self.tables, "delivery_ingest_jobs", "venues"):
                    cur.execute(f"DELETE FROM `{table}`")
                cur.execute("INSERT INTO venues VALUES (7),(8),(9)")
                cur.execute("INSERT INTO delivery_people_state (id,photo_profile_version,archive_build_mode) VALUES (1,2,0)")
            conn.commit()
        finally:
            conn.close()
        self.number = 0

    def add(self, unique, *, group=None, caption="", kind="photo", venue=7, age=None, stamp=None, image_hash=None):
        self.number += 1
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO delivery_media
                    (venue_id,channel_id,message_id,media_group_id,media_type,file_id,
                     file_unique_id,caption,age,created_at,ingest_status,image_hash)
                    VALUES (%s,'test',%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s)""",
                            (venue, self.number, group, kind, "file-" + unique, unique, caption, age,
                             stamp or datetime.now(), image_hash))
                ident = cur.lastrowid
                ingest.enqueue(cur, venue, "test", self.number, group)
            conn.commit()
            return ident
        finally:
            conn.close()

    def settle(self):
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE delivery_ingest_jobs SET received_at=DATE_SUB(NOW(6),INTERVAL 31 SECOND)")
            conn.commit()
        finally:
            conn.close()
        ingest.process_pending()

    def rows(self):
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM delivery_media ORDER BY id DESC")
                return cur.fetchall()
        finally:
            conn.close()

    def test_caption_on_last_member_waits_then_groups_photos_and_video(self):
        self.add("a", group="one")
        ingest.process_pending()
        self.assertIsNone(self.rows()[0]["person_id"])
        self.add("b", group="one", kind="video")
        self.add("c", group="one", caption="人员介绍")
        delivery_staff.ensure_tables()  # An API restart must not split pending albums.
        self.assertTrue(all(row["person_id"] is None for row in self.rows()))
        self.settle()
        rows = self.rows()
        self.assertEqual(len({row["person_id"] for row in rows}), 1)
        self.assertIsNotNone(rows[0]["person_id"])
        self.assertEqual(len(public_person_media(rows)), 3)
        self.settle()
        self.assertEqual(self.rows(), rows)

    def test_uncaptioned_album_splits_video_and_similar_photos_and_scopes_venue(self):
        self.add("a", group="mixed", image_hash="0000000000000000")
        self.add("b", group="mixed", image_hash="0000000000000001")
        self.add("c", group="mixed", kind="video")
        self.add("a", group="other", venue=8)
        self.settle()
        rows = self.rows()
        self.assertEqual(len({row["person_id"] for row in rows}), 4)
        self.assertEqual(len(build_delivery_posts([row for row in rows if row["venue_id"] == 7])), 3)

    def test_republication_adds_only_new_media_but_keeps_new_attendance(self):
        start = datetime(2026, 12, 8, 18)
        end = start + timedelta(hours=12)
        self.add("a", group="old", caption="介绍", stamp=start - timedelta(days=1))
        self.add("video", group="old", kind="video", stamp=start - timedelta(days=1))
        self.settle()
        old_person = self.rows()[0]["person_id"]
        newest = self.add("a", group="today", caption="新说明", stamp=start + timedelta(hours=1))
        self.add("new", group="today", stamp=start + timedelta(hours=1))
        self.settle()
        rows = self.rows()
        self.assertEqual({row["person_id"] for row in rows}, {old_person})
        media = public_person_media(rows)
        self.assertEqual(len(media), 3)
        self.assertIn(newest, {item["id"] for item in media})
        self.assertEqual(attendance_publication(rows, media, start, end, "晚班"), start + timedelta(hours=1))

    def test_conflicting_existing_people_are_not_merged_and_new_material_can_be_resolved(self):
        self.add("a")
        self.add("b")
        self.settle()
        owners = {row["file_unique_id"]: row["person_id"] for row in self.rows()}
        self.add("a", group="conflict", caption="一组")
        self.add("b", group="conflict")
        extra = self.add("new", group="conflict")
        self.settle()
        rows = self.rows()
        conflicted = [row for row in rows if row["media_group_id"] == "conflict"]
        self.assertTrue(all(row["ingest_status"] == "conflict" for row in conflicted))
        self.assertIsNone(next(row for row in rows if row["id"] == extra)["person_id"])
        resolved = ingest.resolve_media(7, [extra], owners["a"], 123)
        self.assertEqual(resolved["person_id"], owners["a"])
        self.assertEqual(ingest.resolve_media(7, [extra], owners["a"], 123), resolved)
        for row in self.rows():
            if row["media_group_id"] is None:
                self.assertEqual(row["person_id"], owners[row["file_unique_id"]])

    def test_late_caption_cannot_merge_previously_separate_profiles(self):
        self.add("a", group="late")
        self.add("b", group="late")
        self.settle()
        before = {row["id"]: row["person_id"] for row in self.rows()}
        self.add("c", group="late", caption="迟到说明")
        self.settle()
        self.assertEqual({row["id"]: row["person_id"] for row in self.rows() if row["id"] in before}, before)
        self.assertTrue(all(row["ingest_status"] == "conflict" for row in self.rows()))

    def test_age_flags_and_deleted_profiles_are_not_reset_by_republication(self):
        self.add("flagged", age=17)
        self.settle()
        owner = self.rows()[0]["person_id"]
        self.add("flagged", group="new", caption="介绍")
        self.add("new-video", group="new", kind="video")
        self.settle()
        rows = self.rows()
        self.assertTrue(all(row["age"] == 17 for row in rows))
        self.assertEqual(public_person_media(rows), [])
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE delivery_people SET deleted_at=NOW() WHERE id=%s", (owner,))
            conn.commit()
        finally:
            conn.close()
        self.add("flagged")
        self.settle()
        self.assertEqual({row["person_id"] for row in self.rows()}, {owner})

    def test_actual_ingest_upsert_preserves_same_file_flags_and_resets_replaced_identity(self):
        source = Path(delivery_staff.__file__).with_name("main.py").read_text(encoding="utf-8")
        function = next(node for node in ast.parse(source).body
                        if isinstance(node, ast.FunctionDef) and node.name == "save_delivery_media")
        query = next(node.value for node in ast.walk(function)
                     if isinstance(node, ast.Constant) and isinstance(node.value, str)
                     and "INSERT INTO delivery_media" in node.value)
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                original_time = datetime(2026, 12, 7, 18)
                values = (7, "edit", 100, None, "photo", "file", "", "old OCR", 17,
                          "0000000000000000", "stable", "a" * 64, original_time, True)
                cur.execute(query, values)
                cur.execute("UPDATE delivery_media SET person_id=123")
                changed = list(values)
                changed[5], changed[7], changed[8], changed[12], changed[13] = "changed-id", None, None, datetime.now(), False
                cur.execute(query, changed)
                cur.execute("SELECT person_id,age,ocr_text,archive_only,created_at FROM delivery_media")
                same = cur.fetchone()
                self.assertEqual((same["person_id"], same["age"], same["ocr_text"], same["archive_only"]),
                                 (123, 17, "old OCR", True))
                self.assertEqual(same["created_at"], original_time)
                changed[5], changed[10], changed[11] = "replacement-file", "replacement", "b" * 64
                cur.execute(query, changed)
                cur.execute("SELECT person_id,age,ocr_text FROM delivery_media")
                self.assertEqual(cur.fetchone(), {"person_id": None, "age": None, "ocr_text": None})
        finally:
            conn.rollback()
            conn.close()

    def test_video_republication_and_identical_photo_bytes_reuse_profiles(self):
        first = self.add("photo-a")
        self.add("video", kind="video")
        self.settle()
        original = {row["media_type"]: row["person_id"] for row in self.rows()}
        second = self.add("photo-b")
        self.add("video", kind="video")
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE delivery_media SET content_sha256=%s WHERE id IN (%s,%s)",
                            ("a" * 64, first, second))
            conn.commit()
        finally:
            conn.close()
        self.settle()
        for row in self.rows():
            self.assertEqual(row["person_id"], original[row["media_type"]])
        self.assertEqual(len(build_delivery_posts(self.rows())), 2)

    def test_partial_registration_failure_rolls_back_and_persistent_job_retries(self):
        self.add("a", group="retry")
        self.add("b", group="retry")
        original = delivery_staff._ensure_person
        attempts = 0

        def fail_second(cur, row):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise pymysql.OperationalError(1213, "injected test failure")
            return original(cur, row)

        with patch.object(delivery_staff, "_ensure_person", side_effect=fail_second), \
                self.assertLogs("delivery_ingest", level="ERROR"):
            self.settle()
        self.assertTrue(all(row["person_id"] is None for row in self.rows()))
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) n FROM delivery_people")
                self.assertEqual(cur.fetchone()["n"], 0)
                cur.execute("SELECT status,error FROM delivery_ingest_jobs")
                job = cur.fetchone()
                self.assertEqual(job["status"], "pending")
                self.assertIn("OperationalError", job["error"])
                cur.execute("UPDATE delivery_ingest_jobs SET retry_at=NULL")
            conn.commit()
        finally:
            conn.close()
        ingest.process_pending()
        self.assertTrue(all(row["person_id"] is not None for row in self.rows()))

    def test_manual_merge_keeps_consumption_profile_and_is_idempotent(self):
        self.add("source")
        self.add("target")
        self.settle()
        owners = {row["file_unique_id"]: row["person_id"] for row in self.rows()}
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO crm_consumptions
                    (id,user_id,service_kind,venue_id,delivery_person_id,service,occurred_at,
                     amount,note,created_at,updated_at)
                    VALUES (%s,1,'delivery',7,%s,'test',NOW(),1,'',NOW(),NOW())""",
                            ("a" * 32, owners["target"]))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaisesRegex(ValueError, "关联消费"):
            delivery_staff.merge_people(owners["target"], owners["source"], 123)
        result = delivery_staff.merge_people(owners["source"], owners["target"], 123)
        self.assertEqual(delivery_staff.merge_people(owners["source"], owners["target"], 123), result)
        self.assertEqual({row["person_id"] for row in self.rows()}, {owners["target"]})
        conn = self.connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT delivery_person_id FROM crm_consumptions")
                self.assertEqual(cur.fetchone()["delivery_person_id"], owners["target"])
        finally:
            conn.close()
