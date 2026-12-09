from datetime import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import staff_archive
from customer_records import RecordConflict


class StaffArchiveTests(unittest.TestCase):
    def test_mingxi_old_draft_does_not_replace_current_shift(self):
        import main
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-1002323001411),
            message_id=123,
            date=datetime(2026, 12, 9, 21, 18).timestamp(),
            text="2026年12月8日 晚班出勤\n9牌989",
            caption=None,
        )
        with patch.object(main, "record_channel_activity"), \
                patch.object(main, "save_ktv_text"), \
                patch.object(main, "save_delivery_text", return_value=False), \
                patch.object(main, "save_daily_attendance") as save:
            main.handle_attendance_text(message)
        save.assert_not_called()

    def test_mingxi_current_overnight_draft_is_accepted(self):
        import main
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-1002323001411),
            message_id=124,
            date=datetime(2026, 12, 10, 1).timestamp(),
            text="2026年12月9日 晚班出勤\n9牌989",
            caption=None,
        )
        with patch.object(main, "record_channel_activity"), \
                patch.object(main, "save_ktv_text"), \
                patch.object(main, "save_delivery_text", return_value=False), \
                patch.object(main, "save_daily_attendance", side_effect=RuntimeError("accepted")):
            with self.assertRaisesRegex(RuntimeError, "accepted"):
                main.handle_attendance_text(message)

    def test_dalang_duty_summary_does_not_create_attendance(self):
        import main
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-1002219327758),
            text="【大浪出勤整理】\n已识别出勤",
            caption=None,
        )
        with patch.object(main, "record_channel_activity") as activity, \
                patch.object(main, "save_daily_attendance") as save:
            main.handle_attendance_text(message)
        activity.assert_not_called()
        save.assert_not_called()

    def test_dalang_archive_repost_does_not_create_attendance(self):
        import main
        message = SimpleNamespace(
            chat=SimpleNamespace(id=-1002219327758),
            message_id=123,
            caption="【大浪人员档案】\n工号：530",
        )
        with patch.object(main, "record_channel_activity") as activity, \
                patch.object(main, "save_technician_photo") as save:
            main.handle_photo_message(message)
        activity.assert_not_called()
        save.assert_not_called()

    def test_fivexiang_and_dihao_archive_reposts_do_not_create_attendance(self):
        from config.channels import STAFF_ARCHIVE_VENUES
        import main
        for venue_id in (5, 6):
            config = STAFF_ARCHIVE_VENUES[venue_id]
            message = SimpleNamespace(
                chat=SimpleNamespace(id=config["channel_id"]),
                message_id=123,
                caption=config["repost_prefix"] + "工号：530",
            )
            with self.subTest(venue_id=venue_id), \
                    patch.object(main, "record_channel_activity") as activity, \
                    patch.object(main, "save_technician_photo") as save:
                main.handle_photo_message(message)
            activity.assert_not_called()
            save.assert_not_called()

    def test_ordinary_or_other_venue_photo_still_reaches_attendance_processing(self):
        import main
        for channel_id, caption in (
            (-1002219327758, "工号：530"),
            (-1002242032486, "【大浪人员档案】\n工号：530"),
        ):
            message = SimpleNamespace(chat=SimpleNamespace(id=channel_id), caption=caption)
            with self.subTest(channel_id=channel_id), \
                    patch.object(main, "record_channel_activity", side_effect=RuntimeError("reached")):
                with self.assertRaisesRegex(RuntimeError, "reached"):
                    main.handle_photo_message(message)

    def test_confident_massage_photo_adds_code_and_schedules_attendance_refresh(self):
        import main

        message = SimpleNamespace(
            chat=SimpleNamespace(id=-1002324026180),
            message_id=501,
            date=1795626000,
            content_type="photo",
            photo=[SimpleNamespace(file_id="file")],
            caption="",
        )
        bot = MagicMock()
        bot.get_file.return_value.file_path = "image"
        bot.download_file.return_value = b"image"
        with patch.object(main, "bot", bot), \
                patch.object(main, "record_channel_activity"), \
                patch.object(main, "save_delivery_media"), \
                patch.object(main, "schedule_footer"), \
                patch.object(main, "parse_caption", return_value=([], "")), \
                patch.object(main, "save_technician_photo", return_value={
                    "id": 42, "status": "matched", "technician_code": "029",
                    "image_hash": "0123456789abcdef",
                }), \
                patch("staff_archive.archive_massage_attendance_photo", return_value={
                    "staff_id": 12,
                }) as archive, \
                patch.object(main, "sync_massage_staff_post") as sync_post, \
                patch.object(main, "record_photo_attendance_code") as record_code, \
                patch.object(main, "schedule_photo_attendance_refresh") as schedule, \
                patch("massage_shift_cleanup.record_photo") as track_photo, \
                patch("massage_shift_cleanup.start_current_shift") as start_shift:
            main.handle_photo_message(message)

        sync_post.assert_called_once_with(bot, 12, "029", 501)
        published_at = datetime.fromtimestamp(message.date)
        archive.assert_called_once_with(
            "029", "file", str(message.chat.id), 501, published_at,
            image_hash="0123456789abcdef",
        )
        record_code.assert_called_once_with("029", published_at)
        schedule.assert_called_once_with(bot, published_at)
        track_photo.assert_called_once_with(message)
        start_shift.assert_called_once_with(published_at, bot=bot)

    def test_conflicting_massage_caption_does_not_archive_or_record_attendance(self):
        import main

        message = SimpleNamespace(
            chat=SimpleNamespace(id=-1002324026180), message_id=501, date=1795626000,
            content_type="photo", photo=[SimpleNamespace(file_id="file")], caption="工号：009",
        )
        bot = MagicMock()
        bot.get_file.return_value.file_path = "image"
        bot.download_file.return_value = b"image"
        with patch.object(main, "bot", bot), \
                patch.object(main, "record_channel_activity"), \
                patch.object(main, "save_delivery_media"), \
                patch.object(main, "schedule_footer"), \
                patch.object(main, "parse_caption", return_value=([], "")), \
                patch.object(main, "save_technician_photo", return_value={
                    "id": 42, "status": "pending_review", "technician_code": None,
                    "candidate_codes": ["009", "090"],
                }), \
                patch("staff_archive.archive_massage_attendance_photo") as archive, \
                patch.object(main, "record_photo_attendance_code") as record_code, \
                patch("massage_shift_cleanup.record_photo"):
            main.handle_photo_message(message)
        archive.assert_not_called()
        record_code.assert_not_called()

    def test_full_staff_list_exceeds_old_page_size_and_retains_visibility_guards(self):
        for admin in (False, True):
            connection = MagicMock()
            cursor = connection.cursor.return_value.__enter__.return_value
            cursor.fetchone.side_effect = [None, {"total": 61}, {"pending": 0}]
            now = datetime.now()
            cursor.fetchall.side_effect = [[{
                "id": ident, "code": str(ident), "first_seen": now, "last_seen": now,
                "blocked": False, "price_tags_json": "[]", "last_roster_at": None,
                "last_photo_at": None, "cover": None, "photo_count": 0,
            } for ident in range(1, 62)], []]
            with self.subTest(admin=admin), patch.object(staff_archive, "get_conn", return_value=connection), \
                    patch.object(staff_archive, "staff_price", return_value=(None, None)):
                result = staff_archive.listing({"venue_id": 1, "mode": "all"}, admin=admin)
            self.assertEqual((result["total"], len(result["members"])), (61, 61))
            self.assertEqual(result["members"][0]["id"], 61)
            sql = cursor.execute.call_args_list[2].args[0]
            self.assertNotIn("OFFSET", sql)
            self.assertIn("m.deleted_at IS NULL", sql)
            if not admin:
                self.assertIn("m.blocked=0", sql)
                self.assertIn("m.adult_confirmed=1", sql)
                self.assertIn("m.venue_id NOT IN (4,5,6)", sql)

    def test_empty_staff_listing_accepts_mysql_tuple(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [None, {"total": 0}, {"pending": 0}]
        cursor.fetchall.side_effect = [(), ()]

        with patch.object(staff_archive, "get_conn", return_value=connection):
            result = staff_archive.listing({"venue_id": 1, "mode": "duty"})

        self.assertEqual(result["members"], [])
        self.assertEqual(result["total"], 0)
        self.assertFalse(result["roster_available"])

    def test_delivery_and_invalid_inputs_are_not_staff_venues(self):
        for value in (3, 7, 8, 9, 10, True, "1", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                staff_archive._venue(value)
        self.assertEqual(staff_archive._venue(1), 1)

    def test_existing_person_is_resolved_in_the_original_time_generation(self):
        cur = Mock()
        cur.fetchone.return_value = {"id": 12}
        seen = datetime(2026, 11, 1, 10)
        self.assertEqual(staff_archive._person(cur, 1, "012", seen), 12)
        sql, args = cur.execute.call_args_list[0].args
        self.assertIn("active_from<=%s", sql)
        self.assertIn("ended_at>%s", sql)
        self.assertNotIn("deleted_at IS NULL", sql)
        self.assertEqual(args, (1, "012", seen, seen))
        self.assertEqual(cur.execute.call_count, 2)

    def test_new_person_creates_a_venue_specific_slot(self):
        cur = Mock()
        cur.fetchone.return_value = None
        cur.lastrowid = 12
        seen = datetime(2026, 11, 1, 10)
        self.assertEqual(staff_archive._person(cur, 2, "012", seen), 12)
        self.assertIn("ON DUPLICATE KEY UPDATE", cur.execute.call_args_list[-1].args[0])
        self.assertEqual(cur.execute.call_args_list[-1].args[1], (2, "012", 12))

    def test_ended_person_replaces_stale_slot_when_photo_is_archived(self):
        cur = Mock()
        cur.fetchone.return_value = None
        cur.lastrowid = 334
        seen = datetime(2026, 11, 23, 4, 35, 53)

        self.assertEqual(staff_archive._person(cur, 2, "820", seen), 334)

        slot_sql, slot_args = cur.execute.call_args_list[-1].args
        self.assertIn("ON DUPLICATE KEY UPDATE staff_id=VALUES(staff_id)", slot_sql)
        self.assertEqual(slot_args, (2, "820", 334))

    @patch("staff_archive.get_conn")
    def test_archive_channel_media_builds_person_and_accepts_video(
        self, get_conn
    ):
        conn = get_conn.return_value
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [None]
        cur.fetchall.return_value = []
        cur.lastrowid = 6

        with patch.object(staff_archive, "_person", return_value=6):
            result = staff_archive.archive_channel_media(
                1,
                "029",
                "video-file",
                "-1002324026180",
                5000,
                datetime(2026, 11, 23, 10),
                media_type="video",
            )

        self.assertEqual(result, {"staff_id": 6, "media_id": 6})
        insert = next(
            call for call in cur.execute.call_args_list
            if "INSERT INTO staff_photos" in call.args[0]
        )
        self.assertIn("media_type", insert.args[0])
        self.assertEqual(insert.args[1][-1], "video")
        conn.commit.assert_called_once()

    @patch("staff_archive.get_conn")
    def test_archive_channel_media_reuses_identical_image_with_new_file_id(self, get_conn):
        cur = get_conn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = [{
            "id": 8, "media_type": "photo", "file_id": "old",
            "image_hash": "0123456789abcdef",
        }]
        with patch.object(staff_archive, "_person", return_value=6):
            result = staff_archive.archive_channel_media(
                1, "029", "new", "-1002324026180", 5001,
                datetime(2026, 11, 23, 10), image_hash="0123456789abcdef",
            )
        self.assertEqual(result["media_id"], 8)
        queries = [call.args[0] for call in cur.execute.call_args_list]
        self.assertTrue(any("SELECT id,media_type,file_id,image_hash" in query for query in queries))
        self.assertFalse(any("INSERT INTO staff_photos" in query for query in queries))

    @patch("massage_channel.register_post")
    @patch("staff_archive.archive_channel_media")
    @patch("staff_archive.get_conn")
    def test_existing_massage_archive_does_not_absorb_new_duty_photo(self, get_conn, archive, register):
        cur = get_conn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [
            {"acquired": 1},
            {"id": 6, "blocked": False, "ended_at": None, "deleted_at": None,
             "archive_msg_id": 4908},
        ]
        result = staff_archive.archive_massage_attendance_photo(
            "029", "file", "-1002324026180", 501, datetime(2026, 12, 1, 12),
        )
        self.assertEqual(result, {"staff_id": 6, "created_post": False})
        archive.assert_not_called()
        register.assert_not_called()

    @patch("massage_channel.register_post", return_value=501)
    @patch("staff_archive.archive_channel_media", return_value={"staff_id": 6})
    @patch("staff_archive.get_conn")
    def test_new_massage_person_photo_becomes_fixed_archive(self, get_conn, archive, register):
        cur = get_conn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [{"acquired": 1}, None]
        seen = datetime(2026, 12, 1, 12)
        result = staff_archive.archive_massage_attendance_photo(
            "118", "file", "-1002324026180", 501, seen, image_hash="0123456789abcdef",
        )
        self.assertEqual(result, {"staff_id": 6, "created_post": True})
        archive.assert_called_once_with(
            1, "118", "file", "-1002324026180", 501, seen,
            media_type="photo", image_hash="0123456789abcdef",
        )
        register.assert_called_once_with(
            6, "118", 501, channel_id="-1002324026180", preserve_existing=True,
        )

    @patch("staff_archive.get_conn")
    @patch("staff_archive.synchronize")
    def test_sync_failure_rolls_back_and_releases_lock(self, synchronize, get_conn):
        conn = get_conn.return_value
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"acquired": 1}
        synchronize.side_effect = RuntimeError("archive unavailable")
        with self.assertRaisesRegex(RuntimeError, "archive unavailable"):
            staff_archive.sync()
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()
        self.assertIn("RELEASE_LOCK", cur.execute.call_args.args[0])
        conn.close.assert_called_once()

    @patch("staff_archive.get_conn")
    @patch("staff_archive.synchronize")
    @patch("visit_stats.admin_ids", return_value=[99])
    def test_repeated_replacement_of_same_original_id_returns_same_new_id(self, admins, synchronize, get_conn):
        conn = get_conn.return_value
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [{"acquired": 1}, {"new_staff_id": 22}]
        result = staff_archive.replace({"staff_id": 12, "confirmed": True}, 99)
        self.assertEqual(result, {"staff_id": 22})
        self.assertFalse(any("INSERT" in call.args[0] for call in cur.execute.call_args_list))
        conn.commit.assert_not_called()

    @patch("staff_archive.get_conn")
    @patch("visit_stats.admin_ids", return_value=[99])
    def test_replacement_requires_authorization_and_explicit_confirmation(self, admins, get_conn):
        for data, actor in (({"staff_id": 12, "confirmed": True}, 88),
                            ({"staff_id": 12}, 99),
                            ({"staff_id": True, "confirmed": True}, 99)):
            with self.subTest(data=data, actor=actor), self.assertRaises(ValueError):
                staff_archive.replace(data, actor)
        get_conn.assert_not_called()

    @patch("staff_archive.get_conn")
    def test_photo_read_keeps_adult_and_active_guards(self, get_conn):
        cur = get_conn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = None
        self.assertIsNone(staff_archive.photo(12))
        sql, args = cur.execute.call_args.args
        self.assertIn("ended_at IS NULL", sql)
        self.assertIn("blocked=0", sql)
        self.assertIn("adult_confirmed=1", sql)
        self.assertIn("deleted_at IS NULL", sql)
        self.assertEqual(args, (12,))

    def test_dalang_four_digit_photo_requires_confident_label_for_auto_archive(self):
        source = {
            "id": 31, "venue_id": 4, "technician_code": None,
            "ocr_text": "工号：2222\n年龄：24", "ocr_confidence": 0.6,
            "file_id": "file", "status": "pending_review", "created_at": datetime.now(),
        }
        cur = Mock()
        cur.fetchall.side_effect = [[], [source]]
        with patch.object(staff_archive, "_person") as person:
            staff_archive.synchronize(cur)
        person.assert_not_called()
        self.assertFalse(any("INSERT INTO staff_photos" in call.args[0]
                             for call in cur.execute.call_args_list))

    def test_synchronize_does_not_convert_massage_duty_photo_to_archive(self):
        source = {
            "id": 31, "venue_id": 1, "technician_code": "029",
            "file_id": "file", "status": "matched", "created_at": datetime.now(),
            "channel_id": "-1002324026180", "msg_id": 501,
        }
        cur = Mock()
        cur.fetchall.side_effect = [[], [source]]
        cur.fetchone.return_value = {"msg_id": 401}
        with patch.object(staff_archive, "_person") as person:
            staff_archive.synchronize(cur)
        person.assert_not_called()
        self.assertFalse(any("INSERT INTO staff_photos" in call.args[0]
                             for call in cur.execute.call_args_list))

    def test_dalang_repeat_photo_updates_duty_without_duplicating_album(self):
        source = {
            "id": 31, "venue_id": 4, "technician_code": None,
            "ocr_text": "工号：2222\n年龄：24", "ocr_confidence": 0.95,
            "file_id": "same-file", "status": "pending_review",
            "created_at": datetime.now(), "image_hash": "1234567890abcdef",
            "channel_id": "-1002219327758", "msg_id": 100,
        }
        cur = Mock()
        cur.fetchall.side_effect = [[], [source], [{"id": 8, "file_id": "same-file", "image_hash": None}]]
        cur.fetchone.side_effect = [None, {"blocked": False, "adult_confirmed": True}]
        with patch.object(staff_archive, "_person", return_value=7):
            staff_archive.synchronize(cur)
        queries = [call.args[0] for call in cur.execute.call_args_list]
        self.assertFalse(any("INSERT INTO staff_photos" in sql for sql in queries))
        self.assertTrue(any("UPDATE staff_photos SET last_seen" in sql for sql in queries))
        self.assertTrue(any("INSERT INTO staff_photo_sources" in sql for sql in queries))

    def test_confident_new_dalang_person_gets_a_photo_archive(self):
        source = {
            "id": 31, "venue_id": 4, "technician_code": None,
            "ocr_text": "工号：2222\n年龄：24", "ocr_confidence": 0.95,
            "file_id": "new-file", "status": "pending_review",
            "created_at": datetime.now(), "image_hash": None,
            "channel_id": "-1002219327758", "msg_id": 100,
        }
        cur = Mock()
        cur.lastrowid = 8
        cur.fetchall.side_effect = [[], [source], []]
        cur.fetchone.side_effect = [None, {"blocked": False, "adult_confirmed": True}]
        with patch.object(staff_archive, "_person", return_value=7) as person:
            staff_archive.synchronize(cur)
        person.assert_called_once_with(cur, 4, "2222", source["created_at"])
        queries = [call.args[0] for call in cur.execute.call_args_list]
        self.assertTrue(any("INSERT INTO staff_photos" in sql for sql in queries))
        insert = next(call for call in cur.execute.call_args_list
                      if "INSERT INTO staff_photo_sources" in call.args[0])
        self.assertEqual(insert.args[1], (31, 7, 8))

    @patch("staff_archive.get_conn")
    def test_description_is_read_only_through_admin_detail(self, get_conn):
        cur = get_conn.return_value.cursor.return_value.__enter__.return_value
        for admin in (False, True):
            member = {"id": 12, "venue_id": 1, "code": "012", "ended_at": None,
                      "blocked": False, "adult_confirmed": True}
            if admin:
                member.update(description="internal only", description_revision=2)
            cur.fetchone.return_value = member
            cur.fetchall.return_value = []
            result = staff_archive.detail({"staff_id": 12}, admin=admin)
            query = cur.execute.call_args_list[-2].args[0]
            self.assertIn("deleted_at IS NULL", query)
            self.assertEqual("description" in result, admin)
            self.assertEqual("description_revision" in query, admin)

    def payload(self, **changes):
        return {"staff_id": 12, "confirmed": True, "description": "  internal note  ",
                "description_revision": 2, **changes}

    @patch("staff_archive.get_conn")
    def test_description_save_trims_versions_and_audits_atomically(self, get_conn):
        conn = get_conn.return_value
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"id": 12, "ended_at": None, "deleted_at": None,
                                    "description_revision": 2}
        result = staff_archive.update_archive(self.payload(), 99)
        self.assertEqual(result["description"], "internal note")
        self.assertEqual(result["description_revision"], 3)
        self.assertIn("FOR UPDATE", cur.execute.call_args_list[0].args[0])
        self.assertEqual(cur.execute.call_args_list[-1].args[1], (12, 99, "description_saved", 13))
        conn.commit.assert_called_once()

    @patch("staff_archive.get_conn")
    def test_archive_update_rejects_invalid_input_before_database(self, get_conn):
        for changes in ({"staff_id": True}, {"confirmed": False}, {"description": None},
                        {"description": "x" * 2001}, {"description_revision": True},
                        {"description_revision": -1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                staff_archive.update_archive(self.payload(**changes), 99)
        get_conn.assert_not_called()

    @patch("staff_archive.get_conn")
    def test_stale_description_and_inactive_archives_are_rejected(self, get_conn):
        conn = get_conn.return_value
        cur = conn.cursor.return_value.__enter__.return_value
        for changes in ({"description_revision": 3}, {"deleted_at": datetime.now()},
                        {"ended_at": datetime.now()}):
            cur.fetchone.return_value = {
                "id": 12, "ended_at": None, "deleted_at": None, "description_revision": 2, **changes}
            with self.subTest(changes=changes), self.assertRaises(RecordConflict):
                staff_archive.update_archive(self.payload(), 99)
        conn.commit.assert_not_called()
        self.assertEqual(conn.rollback.call_count, 3)

    @patch("staff_archive.get_conn")
    def test_deletion_keeps_identity_photos_and_rosters_and_is_idempotent(self, get_conn):
        conn = get_conn.return_value
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"id": 12, "ended_at": None, "deleted_at": None,
                                    "description_revision": 2}
        staff_archive.update_archive({"staff_id": 12, "confirmed": True}, 99, delete=True)
        queries = [call.args[0] for call in cur.execute.call_args_list]
        self.assertTrue(any("SET deleted_at=" in query and "description=NULL" in query for query in queries))
        self.assertFalse(any("DELETE FROM" in query or "SET ended_at=" in query
                             or "staff_slots" in query or "staff_rosters" in query
                             or "staff_photos" in query for query in queries))
        self.assertTrue(any("staff_duty_subscriptions SET enabled=0" in query for query in queries))
        self.assertTrue(any("staff_customer_notifications SET status='cancelled'" in query for query in queries))
        self.assertEqual(cur.execute.call_args_list[-1].args[1], (12, 99, "deleted", 0))
        conn.commit.assert_called_once()
        conn.reset_mock()
        cur.fetchone.return_value = {"id": 12, "ended_at": None, "deleted_at": datetime.now()}
        staff_archive.update_archive({"staff_id": 12, "confirmed": True}, 99, delete=True)
        conn.commit.assert_not_called()
        conn.rollback.assert_called_once()

    @patch("staff_archive.get_conn")
    def test_audit_failure_rolls_back_description(self, get_conn):
        conn = get_conn.return_value
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"id": 12, "ended_at": None, "deleted_at": None,
                                    "description_revision": 2}
        cur.execute.side_effect = [None, None, RuntimeError("audit unavailable")]
        with self.assertRaisesRegex(RuntimeError, "audit unavailable"):
            staff_archive.update_archive(self.payload(), 99)
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()

    def test_deleted_staff_is_not_eligible_for_customer_duty_notifications(self):
        from staff_customer_duty import eligible
        member = {"venue_id": 1, "ended_at": None, "blocked": False,
                  "employment": "", "authorized": True}
        self.assertTrue(eligible(member))
        self.assertFalse(eligible({**member, "deleted_at": datetime.now()}))

    @patch("staff_archive.sync", side_effect=RuntimeError("archive failed"))
    @patch("data_cleanup.get_conn")
    def test_cleanup_does_not_delete_sources_if_archiving_failed(self, get_conn, synchronize):
        from data_cleanup import cleanup_expired_data
        with self.assertRaisesRegex(RuntimeError, "archive failed"):
            cleanup_expired_data()
        get_conn.assert_not_called()
