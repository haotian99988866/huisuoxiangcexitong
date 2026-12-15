import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import api_server


class MassagePhotoAttendanceApiTests(unittest.TestCase):
    def test_get_venues_merges_photo_codes_into_attendance(self):
        venue = {
            "id": 1,
            "name": "名玺水汇按摩",
            "address": "",
            "phone": "",
            "business_hours": "",
            "map_url": "",
            "cover_image": "",
            "search_tags": "",
            "technician_codes": "001,002",
            "status": "active",
            "operational_status": "paused",
            "last_channel_message_at": None,
        }
        attendance = {
            "duty_date": date.today(),
            "technician_codes": "001,002",
            "duty_shift": "晚班",
            "created_at": datetime.now(),
        }
        photos = [
            {
                "id": 10,
                "technician_code": "001",
                "channel_id": "-100123",
                "msg_id": 1001,
                "ocr_text": "",
                "image_hash": None,
            },
            {
                "id": 11,
                "technician_code": "003",
                "channel_id": "-100123",
                "msg_id": 1002,
                "ocr_text": "",
                "image_hash": None,
            },
        ]
        conn = MagicMock()
        cur = conn.cursor.return_value
        cur.fetchall.side_effect = [[venue], photos, []]
        cur.fetchone.return_value = attendance

        with patch.object(api_server, "get_db_connection", return_value=conn), patch(
            "price_catalog.read_catalog", return_value=({}, None)
        ), patch("venue_status.ensure_tables"):
            response = api_server.app.test_client().post(
                "/webhook", json={"action": "get_venues"}
            )

        self.assertEqual(response.status_code, 200)
        result = response.json["venues"][0]
        self.assertEqual(result["technician_list"], ["001", "002", "003"])
        self.assertEqual(result["on_duty_count"], 3)
        self.assertEqual(result["operational_status"], "paused")
        self.assertEqual(
            result["technician_photo_links"]["003"],
            ["https://t.me/c/123/1002"],
        )
