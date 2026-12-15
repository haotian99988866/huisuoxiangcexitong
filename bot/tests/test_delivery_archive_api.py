from datetime import datetime
import unittest
from unittest.mock import MagicMock, patch

import api_server
from flask import Response


class DeliveryArchiveTests(unittest.TestCase):
    def row(self, ident, person_id, age=23, caption="", kind="photo"):
        return {
            "id": ident, "person_id": person_id, "age": age, "caption": caption,
            "media_type": kind, "message_id": ident, "channel_id": "-100123",
            "media_group_id": None, "ocr_text": "", "image_hash": None,
            "created_at": datetime(2026, 11, 4, 20),
        }

    def catalog(self, rows, venue=7, category=None, window=None):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = rows
        window = window or (
            datetime(2026, 11, 4, 18), datetime(2026, 11, 5, 6), "晚班",
        )
        with patch.object(api_server, "get_db_connection", return_value=conn), \
                patch.object(api_server, "current_shift_window", return_value=window):
            result = api_server.delivery_archive(venue, category)
        query = cur.execute.call_args.args[0]
        self.assertIn("p.deleted_at IS NULL", query)
        self.assertIn("p.consent_status='granted'", query)
        self.assertNotIn("delivery_person_notes", query)
        self.assertNotIn("delivery_person_attachments", query)
        return result

    def test_public_archive_allows_unknown_and_hides_underage_flags(self):
        rows = [self.row(4, 4, None), self.row(3, 3, 17), self.row(2, 2, kind="video"),
                self.row(1, 1)]
        result = self.catalog(rows)
        self.assertEqual([person["id"] for person in result["people"]], [4, 2, 1])
        self.assertTrue(result["people"][1]["on_duty"])
        self.assertTrue(result["people"][2]["on_duty"])
        self.assertEqual(set(result["people"][2]), {"id", "media", "on_duty", "attendance_overlay"})
        self.assertEqual(result["people"][2]["media"], [{"id": 1, "type": "photo"}])

    def test_day_shift_publication_is_included_in_delivery_archive_attendance(self):
        start = datetime(2026, 11, 5, 6)
        end = datetime(2026, 11, 5, 18)
        row = self.row(1, 1)
        row["created_at"] = start
        result = self.catalog([row], window=(start, end, "白班"))
        self.assertTrue(result["people"][0]["on_duty"])
        self.assertEqual(result["people"][0]["attendance_overlay"], "白班出勤")

    def test_get_venues_returns_delivery_posts_in_both_shift_windows(self):
        venue = {
            "id": 7, "name": "西港外送", "address": "", "phone": "",
            "business_hours": "", "map_url": "", "cover_image": "",
            "search_tags": "", "technician_codes": "", "status": "active",
            "operational_status": None, "last_channel_message_at": None,
        }
        for start, end, shift in (
            (datetime(2026, 11, 5, 6), datetime(2026, 11, 5, 18), "白班"),
            (datetime(2026, 11, 5, 18), datetime(2026, 11, 6, 6), "晚班"),
        ):
            row = {
                "id": 1, "person_id": 12, "message_id": 100, "channel_id": "-100123",
                "media_group_id": None, "media_type": "photo", "caption": "",
                "age": 23, "ocr_text": "", "image_hash": None, "file_id": "file",
                "file_unique_id": "unique", "content_sha256": None, "ingest_status": "ready",
                "created_at": start,
            }
            conn = MagicMock()
            cur = conn.cursor.return_value
            cur.fetchall.side_effect = [[venue], [row], []]
            cur.fetchone.return_value = None
            with self.subTest(shift=shift), \
                    patch.object(api_server, "get_db_connection", return_value=conn), \
                    patch("price_catalog.read_catalog", return_value=({}, None)), \
                    patch("price_catalog.delivery_label", return_value="外送"), \
                    patch("venue_status.ensure_tables"), \
                    patch.object(api_server, "current_shift_window", return_value=(start, end, shift)), \
                    patch.object(api_server, "attach_delivery_archive_media"):
                response = api_server.app.test_client().post(
                    "/webhook", json={"action": "get_venues"},
                )
            self.assertEqual(response.status_code, 200)
            result = response.json["venues"][0]
            self.assertEqual(result["current_shift"], shift)
            self.assertEqual(len(result["delivery_posts"]), 1)

    def test_historical_archive_does_not_require_current_duty(self):
        row = self.row(1, 1)
        row["created_at"] = datetime(2026, 11, 3, 20)
        result = self.catalog([row])
        self.assertEqual(len(result["people"]), 1)
        self.assertFalse(result["people"][0]["on_duty"])

    def test_captioned_pending_album_is_one_temporary_card_without_internal_fields(self):
        photo = self.row(3, None, caption="公开介绍")
        video = self.row(2, None, kind="video")
        for row in (photo, video):
            row.update(media_group_id="pending", ingest_status="pending",
                       file_id="private-file", file_unique_id=f"unique-{row['id']}",
                       content_sha256=None)
        result = self.catalog([photo, video, self.row(1, 10)])
        self.assertEqual([person["id"] for person in result["people"]], [10])
        self.assertEqual(result["provisional"], [{
            "id": "g3", "media": [{"id": 3, "type": "photo"}, {"id": 2, "type": "video"}],
            "on_duty": True, "attendance_overlay": "待关联档案",
            "provisional": True, "description": "公开介绍",
        }])

    def test_pending_video_uses_temporary_duty_card_but_historical_photo_does_not(self):
        old_photo = self.row(1, None)
        old_photo["created_at"] = datetime(2026, 11, 3, 20)
        result = self.catalog([self.row(2, None, kind="video"), old_photo])
        self.assertEqual(result["provisional"], [{
            "id": "m2", "media": [{"id": 2, "type": "video"}],
            "on_duty": True, "attendance_overlay": "待关联档案",
            "provisional": True, "description": "",
        }])

    def test_archive_only_standalone_video_is_not_counted_as_duty_in_any_delivery_category(self):
        video = self.row(1, 10, kind="video")
        for venue in (7, 8, 9):
            with self.subTest(venue=venue):
                self.assertTrue(self.catalog([video], venue)["people"][0]["on_duty"])
                self.assertFalse(self.catalog([{**video, "archive_only": True}], venue)["people"][0]["on_duty"])

    def test_split_profiles_do_not_expose_video_from_historically_flagged_album(self):
        photo = self.row(1, 10, age=17)
        video = self.row(2, 11, kind="video", age=None)
        photo["media_group_id"] = video["media_group_id"] = "historical-mixed"
        result = self.catalog([video, photo])
        self.assertEqual(result["people"], [])
        self.assertEqual(result["provisional"], [])

    def test_public_description_comes_from_channel_caption_not_internal_fields(self):
        row = self.row(1, 10, caption="  公开频道介绍  ")
        row.update(file_id="private-file", file_unique_id="private-unique",
                   content_sha256="a" * 64, ingest_status="ready")
        person = self.catalog([row])["people"][0]
        self.assertEqual(person["description"], "公开频道介绍")
        self.assertEqual(set(person), {
            "id", "media", "on_duty", "attendance_overlay", "description",
        })

    def test_removed_apple_archive_is_not_accessible(self):
        for category in (None, "small", "red"):
            with self.subTest(category=category), self.assertRaises(ValueError):
                api_server.delivery_archive(10, category)

    def test_invalid_category_or_venue_is_rejected(self):
        for venue, category in [(1, None), (True, None), (7, "small"), (10, "invalid")]:
            with self.subTest(venue=venue, category=category), self.assertRaises(ValueError):
                api_server.delivery_archive(venue, category)

    def test_attendance_details_include_matching_archive_media(self):
        rows = [self.row(4, 12)]
        posts = [{"media": [{"id": 4, "type": "photo"}], "category": None}]
        complete = [{"id": 4, "type": "photo"}, {"id": 2, "type": "video"}]
        with patch.object(api_server, "delivery_archive", return_value={"people": [
                {"id": 12, "media": complete}]}):
            api_server.attach_delivery_archive_media(7, rows, posts)
        self.assertEqual(posts[0]["media"], complete)

    def test_attendance_does_not_mix_people_or_cross_apple_categories(self):
        rows = [self.row(4, 12), self.row(3, 13)]
        posts = [{"media": [{"id": 4, "type": "photo"}, {"id": 3, "type": "video"}]},
                 {"media": [{"id": 4, "type": "photo"}], "category": "small"}]
        with patch.object(api_server, "delivery_archive", return_value={"people": []}) as archive:
            api_server.attach_delivery_archive_media(10, rows, posts)
        archive.assert_called_once_with(10, "small")
        self.assertEqual(len(posts[0]["media"]), 2)
        self.assertEqual(len(posts[1]["media"]), 1)

    def test_tenant_scope_enforced_and_public_response_not_cached(self):
        client = api_server.app.test_client()
        with patch.object(api_server, "load_tenant", return_value={"venue_ids": [7]}), \
                patch.object(api_server, "delivery_archive", return_value={"people": []}) as catalog:
            response = client.post("/webhook", headers={"X-Tenant": "test-shop"}, json={
                "action": "get_delivery_archive", "venue_id": 8,
            })
            self.assertEqual(response.status_code, 403)
            catalog.assert_not_called()
            response = client.post("/webhook", headers={"X-Tenant": "test-shop"}, json={
                "action": "get_delivery_archive", "venue_id": 7,
            })
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")

    def test_media_endpoint_allows_unknown_and_blocks_underage(self):
        client = api_server.app.test_client()
        for kind in ("photo", "video"):
            for age, expected in ((None, 200), (17, 404)):
                with self.subTest(kind=kind, age=age):
                    target = self.row(1, None, age=age, kind=kind)
                    target.update(venue_id=7, file_id="file", deleted_at=None,
                                  merged_into_id=None, consent_status=None)
                    conn = MagicMock()
                    conn.cursor.return_value.__enter__.return_value.fetchone.return_value = target
                    with patch.object(api_server, "get_db_connection", return_value=conn), \
                            patch.object(api_server, "_telegram_image", return_value=Response("photo")), \
                            patch.object(api_server, "cached_video_response", return_value=Response("video")):
                        self.assertEqual(client.get("/delivery-media/1").status_code, expected)

    def test_duplicate_source_media_link_remains_available(self):
        target = self.row(1, 10)
        target.update(venue_id=7, file_id="same-file", file_unique_id="same-unique",
                      deleted_at=None, merged_into_id=None, consent_status="granted")
        newer = {**target, "id": 2, "message_id": 2}
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = target
        cur.fetchall.return_value = [newer, target]
        with patch.object(api_server, "get_db_connection", return_value=conn), \
                patch.object(api_server, "_telegram_image", return_value=Response("photo")):
            response = api_server.app.test_client().get("/delivery-media/1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"photo")
