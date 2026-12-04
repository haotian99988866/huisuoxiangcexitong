import unittest
import io
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image, ImageDraw
from technician_photo_ocr import (
    classify_ocr_detections,
    extract_labeled_technician_code,
    extract_technician_category,
    extract_technician_profile,
    match_pending_technician_photos,
    recognize_technician_code,
    save_technician_photo,
    _massage_archive_match,
    _massage_badge_crop,
)


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.update_parameters = []
        self.rowcount = 0

    def execute(self, query, parameters=None):
        if query.lstrip().startswith("UPDATE"):
            self.update_parameters.append(parameters)
            self.rowcount = 1

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeConnection:
    def __init__(self, rows):
        self.fake_cursor = FakeCursor(rows)

    def cursor(self):
        return self.fake_cursor

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class ClassifyOcrDetectionsTests(unittest.TestCase):
    def test_saved_photo_uses_existing_detections_and_preserves_confidence(self):
        attendance_conn = MagicMock()
        attendance_conn.cursor.return_value.fetchone.return_value = None
        save_conn = MagicMock()
        save_conn.cursor.return_value.lastrowid = 42
        detections = [(None, "工号 530", 0.95)]
        from datetime import date
        with patch("technician_photo_ocr.get_conn", side_effect=[attendance_conn, save_conn]), \
                patch("technician_photo_ocr.compute_hash", return_value="hash"), \
                patch("technician_photo_ocr.recognize_technician_code") as recognize:
            result = save_technician_photo(
                4, "channel", 123, "file", b"image", date(2026, 11, 25),
                detections=detections,
            )
        recognize.assert_not_called()
        self.assertEqual(result["technician_code"], "530")
        self.assertEqual(result["ocr_confidence"], 0.95)
        self.assertEqual(result["status"], "matched")

    def test_extracts_labeled_code_from_a_following_ocr_line(self):
        self.assertEqual(
            extract_labeled_technician_code("大浪淘沙\n工号：\n039\n年龄：20"),
            "039",
        )

    def test_normalizes_ocr_comma_inside_labeled_code(self):
        self.assertEqual(
            extract_labeled_technician_code("工号\n1,00\n年龄\n23岁"),
            "100",
        )

    def test_extracts_korea_08_code_from_dihao_photo_label(self):
        self.assertEqual(
            extract_labeled_technician_code(
                "帝豪国际会所\n韩国8\n身高:165\n年龄：21"
            ),
            "韩国08",
        )

    def test_extracts_car_model_code_from_a_labeled_ocr_line(self):
        self.assertEqual(
            extract_labeled_technician_code("工号：\n车模6666\n年龄：24"),
            "6666",
        )

    def test_extracts_code_from_category_and_number_on_separate_or_same_line(self):
        self.assertEqual(
            extract_labeled_technician_code("工号\n皇后520\n身高\n166"),
            "520",
        )
        self.assertEqual(
            extract_labeled_technician_code("工号至尊919\n年龄23"),
            "919",
        )
        self.assertEqual(
            extract_labeled_technician_code("工号\n3牌318\n身高\n166"),
            "318",
        )
        self.assertEqual(
            extract_labeled_technician_code("佳丽：722\n年龄：22"),
            "722",
        )
        self.assertEqual(
            extract_labeled_technician_code("艺人：620\n年龄：23"),
            "620",
        )

    def test_extracts_dihao_profile_fields_with_ocr_semicolon_delimiters(self):
        profile = extract_technician_profile(
            ["工号：06\n身高；165\n年龄；22\n胸围；C真\n籍贯；越南"],
            "06",
        )

        self.assertEqual(profile["height"], "165")
        self.assertEqual(profile["age"], "22")
        self.assertEqual(profile["bust"], "C")
        self.assertEqual(profile["origin"], "越南")

    def test_rejects_ambiguous_labeled_codes(self):
        self.assertIsNone(
            extract_labeled_technician_code("工号：039\n编号：109")
        )

    def test_extracts_one_explicit_category_from_photo_text(self):
        self.assertEqual(
            extract_technician_category("五象大浪淘沙\n工号：530\n类别：1牌"),
            "1牌",
        )

    def test_does_not_guess_when_photo_contains_multiple_categories(self):
        self.assertIsNone(extract_technician_category("至尊活动\n佳丽活动"))

    def test_does_not_extract_unlabeled_numbers(self):
        self.assertIsNone(extract_labeled_technician_code("年龄：24\n身高：165"))

    def test_extracts_kaidi_photo_details_without_poster_text(self):
        profile = extract_technician_profile(
            [
                "大浪淘沙国际水汇\n工号：\n530\n年龄：24\n身高：\n1,63\n"
                "体重：\n90斤\n胸围：\n34D(真\n产地：\n越南\n"
                "特色：\n体贴入微\n3通，3P\n"
                "09 \"Give a girl the right kind of shoes\"\nMarilyn Monroe"
            ],
            "530",
        )

        self.assertEqual(profile["age"], "24")
        self.assertEqual(profile["height"], "163")
        self.assertEqual(profile["weight"], "90斤")
        self.assertEqual(profile["bust"], "D(真")
        self.assertEqual(profile["origin"], "越南")
        self.assertEqual(profile["service_description"], "体贴入微\n3通，3P")

    def test_extracts_service_description_after_large_feature_label(self):
        profile = extract_technician_profile(
            ["产地:越南\n大特色\n服务一流多多\n服务态度好"],
            "919",
        )

        self.assertEqual(profile["origin"], "越南")
        self.assertEqual(
            profile["service_description"],
            "服务一流多多\n服务态度好",
        )

    def test_extracts_profile_fields_and_deduplicates_service_description(self):
        profile = extract_technician_profile(
            [
                "工号:288\n年龄：24\n身高:165\n胸围:C(真)\n体重:49KG\n"
                "籍贯:中国\n乖巧懂事,群P,深喉旋转",
                "工号:288\n年龄：24\n身高:165\n胸围:C(真)\n体重:49KG\n"
                "籍贯:中国\n乖巧懂事,群P,深喉旋转\n服务超群,独家口技",
            ],
            "288",
        )

        self.assertEqual(
            profile,
            {
                "technician_code": "288",
                "age": "24",
                "height": "165",
                "bust": "C(真)",
                "weight": "49KG",
                "origin": "中国",
                "service_description": "乖巧懂事,群P,深喉旋转\n服务超群,独家口技",
            },
        )

    def test_matches_one_confident_code_in_roster(self):
        result = classify_ocr_detections(
            [([[]], "098", 0.95)],
            ["098", "021"],
        )

        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["technician_code"], "098")

    def test_mingxi_massage_accepts_one_explicitly_labeled_code_without_roster(self):
        result = classify_ocr_detections(
            [
                ([[]], "工号：029", 0.93),
                ([[]], "年龄：24", 0.99),
                ([[]], "身高：165", 0.98),
            ],
            [],
            venue_id=1,
        )

        self.assertEqual(result["candidate_codes"], ["029"])
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["technician_code"], "029")

    def test_mingxi_massage_does_not_add_unlabeled_photo_number_without_roster(self):
        result = classify_ocr_detections(
            [([[]], "029", 0.95)],
            [],
            venue_id=1,
        )

        self.assertEqual(result["status"], "pending_review")
        self.assertIsNone(result["technician_code"])

    @patch("technician_photo_ocr.get_conn")
    def test_massage_archive_match_accepts_unique_code_or_new_person(self, get_conn):
        cursor = get_conn.return_value.cursor.return_value.__enter__.return_value
        def member(staff_id, code, image_hash):
            return {"id": staff_id, "code": code, "image_hash": image_hash,
                    "active_from": datetime(2020, 1, 1), "ended_at": None,
                    "deleted_at": None, "blocked": False, "current_staff_id": staff_id}
        cursor.fetchall.return_value = [member(1, "029", "0000000000000000"),
                                       member(2, "066", "ffffffffffffffff")]
        result = {"status": "pending_review", "candidate_codes": ["29"],
                  "ocr_confidence": 0.99, "ocr_text": "29\n中国"}
        now = datetime(2026, 12, 1, 12)
        self.assertEqual(_massage_archive_match(result, "0000000000000001", now), "029")
        self.assertEqual(_massage_archive_match(result, "aaaaaaaaaaaaaaaa", now), "029")
        self.assertIsNone(_massage_archive_match(result, "ffffffffffffffff", now))
        cursor.fetchall.return_value.append(member(3, "29", "0000000000000000"))
        self.assertIsNone(_massage_archive_match(result, "0000000000000001", now))
        cursor.fetchall.return_value = []
        self.assertEqual(_massage_archive_match(result, None, now), "29")
        blocked = member(4, "029", None)
        blocked["blocked"] = True
        cursor.fetchall.return_value = [blocked]
        self.assertIsNone(_massage_archive_match(result, None, now))

    @patch("technician_photo_ocr.get_conn")
    def test_massage_archive_match_rejects_multiple_numbers_or_low_confidence(self, get_conn):
        now = datetime(2026, 12, 1, 12)
        for result in (
            {"status": "pending_review", "candidate_codes": ["29", "66"], "ocr_confidence": 0.99, "ocr_text": "29\n66"},
            {"status": "pending_review", "candidate_codes": ["29"], "ocr_confidence": 0.69, "ocr_text": "29"},
            {"status": "pending_review", "candidate_codes": ["29"], "ocr_confidence": 0.99, "ocr_text": "年龄\n29"},
            {"status": "pending_review", "candidate_codes": ["29"], "ocr_confidence": 0.99, "ocr_text": "29岁"},
        ):
            self.assertIsNone(_massage_archive_match(result, "0000000000000000", now))
        get_conn.assert_not_called()

    def test_massage_photo_creates_new_code_without_a_draft(self):
        attendance_conn = MagicMock()
        attendance_conn.cursor.return_value.fetchone.return_value = None
        archive_conn = MagicMock()
        archive_conn.cursor.return_value.__enter__.return_value.fetchall.return_value = []
        save_conn = MagicMock()
        with patch("technician_photo_ocr.get_conn", side_effect=[
                attendance_conn, archive_conn, save_conn,
        ]), patch("technician_photo_ocr.compute_hash", return_value=None):
            result = save_technician_photo(
                1, "channel", 123, "file", b"image", date(2026, 12, 1),
                published_at=datetime(2026, 12, 1, 12),
                detections=[(None, "118", 0.95), (None, "中国", 0.98)],
            )
        self.assertEqual((result["status"], result["technician_code"]), ("matched", "118"))

    def test_massage_orientation_disagreement_is_not_auto_matched(self):
        image = io.BytesIO()
        Image.new("RGB", (10, 10), "white").save(image, format="PNG")
        engine = MagicMock(side_effect=[
            SimpleNamespace(txts=("90",), scores=(0.99,)),
            SimpleNamespace(txts=("06",), scores=(0.99,)),
        ])
        with patch("technician_photo_ocr._get_engine", return_value=engine):
            result = recognize_technician_code(image.getvalue(), ["090"], venue_id=1)
        self.assertEqual(result["status"], "pending_review")
        self.assertEqual(result["candidate_codes"], ["06", "90"])
        self.assertEqual(result["ocr_error"], "OrientationConflict")
        self.assertIsNone(result["technician_code"])

    def test_upright_badge_resolves_rotated_digit_error(self):
        image = Image.new("RGB", (500, 500), "white")
        draw = ImageDraw.Draw(image)
        draw.ellipse((70, 80, 240, 250), fill=(240, 20, 20))
        draw.ellipse((240, 80, 410, 250), fill=(240, 20, 20))
        draw.polygon([(70, 165), (410, 165), (240, 360)], fill=(240, 20, 20))
        array = np.asarray(image)
        self.assertIsNotNone(_massage_badge_crop(array))
        self.assertIsNone(_massage_badge_crop(np.ascontiguousarray(array[::-1, ::-1])))
        content = io.BytesIO()
        image.save(content, format="PNG")
        engine = MagicMock(side_effect=[
            SimpleNamespace(txts=("60",), scores=(0.99,)),
            SimpleNamespace(txts=("09", "中国"), scores=(0.99, 0.99)),
        ])
        with patch("technician_photo_ocr._get_engine", return_value=engine):
            result = recognize_technician_code(content.getvalue(), [], venue_id=1)
        self.assertEqual(result["candidate_codes"], ["09"])
        self.assertIsNone(result["ocr_error"])

    def test_badge_and_explicit_label_conflict_requires_review(self):
        content = io.BytesIO()
        Image.new("RGB", (10, 10), "white").save(content, format="PNG")
        engine = MagicMock(side_effect=[
            SimpleNamespace(txts=("工号：060",), scores=(0.99,)),
            SimpleNamespace(txts=("09",), scores=(0.99,)),
        ])
        with patch("technician_photo_ocr._get_engine", return_value=engine), \
                patch("technician_photo_ocr._massage_badge_crop", return_value=np.zeros((2, 2, 3))):
            result = recognize_technician_code(content.getvalue(), ["060"], venue_id=1)
        self.assertEqual(result["status"], "pending_review")
        self.assertEqual(result["ocr_error"], "BadgeConflict")
        self.assertIsNone(result["technician_code"])

    def test_massage_photo_only_shift_can_match_another_archived_photo(self):
        attendance_conn = MagicMock()
        attendance_conn.cursor.return_value.fetchone.return_value = {
            "duty_date": date(2026, 12, 1), "technician_codes": "021",
            "attendance_origin": "photo",
        }
        save_conn = MagicMock()
        with patch("technician_photo_ocr.get_conn", side_effect=[attendance_conn, save_conn]), \
                patch("technician_photo_ocr.compute_hash", return_value="0000000000000000"), \
                patch("technician_photo_ocr._massage_archive_match", return_value="029"):
            result = save_technician_photo(
                1, "channel", 123, "file", b"image", date(2026, 12, 1),
                published_at=datetime(2026, 12, 1, 12), detections=[(None, "29", 0.95)])
        self.assertEqual((result["status"], result["technician_code"]), ("matched", "029"))

    def test_massage_text_shift_does_not_use_archive_fallback(self):
        attendance_conn = MagicMock()
        attendance_conn.cursor.return_value.fetchone.return_value = {
            "duty_date": date(2026, 12, 1), "technician_codes": "021",
            "attendance_origin": "text",
        }
        save_conn = MagicMock()
        with patch("technician_photo_ocr.get_conn", side_effect=[attendance_conn, save_conn]), \
                patch("technician_photo_ocr.compute_hash", return_value="0000000000000000"), \
                patch("technician_photo_ocr._massage_archive_match") as archive_match:
            result = save_technician_photo(
                1, "channel", 123, "file", b"image", date(2026, 12, 1),
                published_at=datetime(2026, 12, 1, 12), detections=[(None, "29", 0.95)])
        archive_match.assert_not_called()
        self.assertEqual(result["status"], "pending_review")

    def test_photo_only_roster_does_not_bypass_image_check(self):
        attendance_conn = MagicMock()
        attendance_conn.cursor.return_value.fetchone.return_value = {
            "duty_date": date(2026, 12, 1), "technician_codes": "029",
            "attendance_origin": "photo",
        }
        save_conn = MagicMock()
        with patch("technician_photo_ocr.get_conn", side_effect=[attendance_conn, save_conn]), \
                patch("technician_photo_ocr.compute_hash", return_value="0000000000000000"), \
                patch("technician_photo_ocr._massage_archive_match", return_value=None):
            result = save_technician_photo(
                1, "channel", 123, "file", b"image", date(2026, 12, 1),
                published_at=datetime(2026, 12, 1, 12), detections=[(None, "29", 0.95)])
        self.assertEqual(result["status"], "pending_review")

    def test_caption_labeled_code_is_saved_as_attendance_for_its_shift(self):
        attendance_conn = MagicMock()
        attendance_conn.cursor.return_value.fetchone.return_value = None
        save_conn = MagicMock()
        save_conn.cursor.return_value.lastrowid = 42
        shift_start = datetime(2026, 11, 29, 18)
        shift_end = datetime(2026, 11, 30, 6)
        with patch("technician_photo_ocr.get_conn", side_effect=[
            attendance_conn, save_conn,
        ]), patch(
            "technician_photo_ocr.current_shift_window",
            return_value=(shift_start, shift_end, "晚班"),
        ), patch(
            "technician_photo_ocr.compute_hash", return_value="hash",
        ):
            result = save_technician_photo(
                1,
                "channel",
                123,
                "file",
                b"image",
                date(2026, 11, 30),
                published_at=datetime(2026, 11, 30, 1),
                detections=[],
                labeled_code="029",
            )

        saved = save_conn.cursor.return_value.execute.call_args.args[1]
        self.assertEqual(saved[1], date(2026, 11, 29))
        self.assertEqual(saved[2], "029")
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["technician_code"], "029")

    def test_massage_caption_conflict_does_not_override_ocr(self):
        for recognition in (
            {"candidate_codes": ["090"], "technician_code": "090", "status": "matched",
             "ocr_confidence": 0.95, "ocr_error": None, "ocr_text": "090"},
            {"candidate_codes": ["090", "009"], "technician_code": None,
             "status": "pending_review", "ocr_confidence": 0.95,
             "ocr_error": "OrientationConflict", "ocr_text": "090"},
        ):
            with self.subTest(recognition=recognition):
                attendance_conn = MagicMock()
                attendance_conn.cursor.return_value.fetchone.return_value = None
                save_conn = MagicMock()
                with patch("technician_photo_ocr.get_conn", side_effect=[attendance_conn, save_conn]), \
                        patch("technician_photo_ocr.compute_hash", return_value="hash"), \
                        patch("technician_photo_ocr.recognize_technician_code", return_value=recognition):
                    result = save_technician_photo(
                        1, "channel", 123, "file", b"image", date(2026, 12, 1),
                        published_at=datetime(2026, 12, 1, 12), labeled_code="009",
                    )
                self.assertEqual(result["status"], "pending_review")
                self.assertIsNone(result["technician_code"])

    def test_dalang_four_digit_label_matches_without_a_roster(self):
        result = classify_ocr_detections(
            [([[]], "工号：2222", 0.95)], [], venue_id=4,
        )
        self.assertEqual(result["candidate_codes"], ["2222"])
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["technician_code"], "2222")

    def test_wuxiang_category_label_matches_without_roster_noise(self):
        result = classify_ocr_detections(
            [
                ([[]], "五象·大浪淘沙", 0.99),
                ([[]], "工号", 0.99),
                ([[]], "至尊939", 0.99),
                ([[]], "身高", 0.99),
                ([[]], "160", 0.99),
                ([[]], "体重", 0.99),
                ([[]], "49kg", 0.99),
                ([[]], "年龄", 0.99),
                ([[]], "22岁", 0.99),
            ],
            [],
            venue_id=5,
        )
        self.assertEqual(result["candidate_codes"], ["939"])
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["technician_code"], "939")

    def test_dalang_four_digit_label_does_not_match_an_age_as_a_code(self):
        result = classify_ocr_detections(
            [([[]], "工号：2222", 0.95), ([[]], "年龄：24", 0.99)],
            ["024"], venue_id=4,
        )
        self.assertEqual(result["candidate_codes"], ["2222"])
        self.assertEqual(result["status"], "pending_review")
        self.assertIsNone(result["technician_code"])

    def test_dalang_conflicting_labels_do_not_match_an_unrelated_roster_code(self):
        result = classify_ocr_detections(
            [([[]], "工号：2222", 0.95), ([[]], "编号：024", 0.99)],
            ["024"], venue_id=4,
        )
        self.assertEqual(result["status"], "pending_review")
        self.assertIsNone(result["technician_code"])

    def test_dalang_unlabeled_four_digits_do_not_match_age_in_roster(self):
        result = classify_ocr_detections(
            [([[]], "2222", 0.95), ([[]], "年龄：24", 0.99)],
            ["024"], venue_id=4,
        )
        self.assertEqual(result["status"], "pending_review")
        self.assertIsNone(result["technician_code"])

    def test_matches_code_without_leading_zero_to_roster_format(self):
        result = classify_ocr_detections(
            [([[]], "21", 0.95)],
            ["021", "050"],
        )

        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["technician_code"], "021")

    def test_matches_plate_code_without_treating_plate_number_as_code(self):
        result = classify_ocr_detections(
            [([[]], "9牌969", 0.95)],
            ["969"],
            venue_id=2,
        )

        self.assertEqual(result["candidate_codes"], ["969"])
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["technician_code"], "969")

    def test_matches_explicit_plate_code_without_an_attendance_draft(self):
        result = classify_ocr_detections(
            [([[]], "工号：288", 0.95)],
            [],
            venue_id=2,
        )

        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["technician_code"], "288")

    def test_unmatched_plate_code_caption_can_confirm_a_photo_code(self):
        attendance_conn = MagicMock()
        attendance_conn.cursor.return_value.fetchone.return_value = None
        save_conn = MagicMock()
        save_conn.cursor.return_value.lastrowid = 42

        with patch(
            "technician_photo_ocr.get_conn",
            side_effect=[attendance_conn, save_conn],
        ), patch("technician_photo_ocr.compute_hash", return_value="hash"):
            result = save_technician_photo(
                2,
                "channel",
                123,
                "file",
                b"image",
                date(2026, 11, 30),
                published_at=datetime(2026, 11, 30, 20),
                detections=[(None, "年龄：24", 0.95)],
                labeled_code="969",
            )

        self.assertEqual(result["technician_code"], "969")
        self.assertEqual(result["status"], "matched")
        saved_photo = save_conn.cursor.return_value.execute.call_args.args[1]
        self.assertEqual(saved_photo[1], date(2026, 11, 30))

    def test_conflicting_plate_photo_caption_and_ocr_stays_for_review(self):
        attendance_conn = MagicMock()
        attendance_conn.cursor.return_value.fetchone.return_value = {
            "duty_date": date(2026, 11, 30),
            "technician_codes": "011",
        }
        save_conn = MagicMock()
        save_conn.cursor.return_value.lastrowid = 43

        with patch(
            "technician_photo_ocr.get_conn",
            side_effect=[attendance_conn, save_conn],
        ), patch("technician_photo_ocr.compute_hash", return_value="hash"):
            result = save_technician_photo(
                2,
                "channel",
                124,
                "file",
                b"image",
                date(2026, 11, 30),
                published_at=datetime(2026, 11, 30, 20),
                detections=[(None, "工号：011", 0.95)],
                labeled_code="969",
            )

        self.assertEqual(result["status"], "pending_review")
        self.assertIsNone(result["technician_code"])
        self.assertEqual(result["candidate_codes"], ["011", "969"])

    def test_prefers_labeled_plate_code_over_profile_numbers(self):
        result = classify_ocr_detections(
            [
                ([[]], "工号:288", 0.96),
                ([[]], "年龄:24", 0.99),
                ([[]], "身高:165", 0.98),
                ([[]], "体重:49KG", 0.97),
            ],
            ["288", "286"],
            venue_id=2,
        )

        self.assertEqual(result["candidate_codes"], ["288"])
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["technician_code"], "288")

    def test_keeps_ambiguous_normalized_roster_codes_for_review(self):
        result = classify_ocr_detections(
            [([[]], "21", 0.95)],
            ["021", "21"],
        )

        self.assertEqual(result["status"], "pending_review")
        self.assertIsNone(result["technician_code"])

    def test_leaves_low_confidence_code_for_review(self):
        result = classify_ocr_detections(
            [([[]], "098", 0.69)],
            ["098"],
        )

        self.assertEqual(result["status"], "pending_review")
        self.assertIsNone(result["technician_code"])

    def test_explicit_plate_label_below_confidence_threshold_stays_pending(self):
        result = classify_ocr_detections(
            [([[]], "工号：288", 0.69)],
            [],
            venue_id=2,
        )

        self.assertEqual(result["status"], "pending_review")
        self.assertIsNone(result["technician_code"])

    def test_leaves_multiple_codes_for_review(self):
        result = classify_ocr_detections(
            [([[]], "098 021", 0.96)],
            ["098", "021"],
        )

        self.assertEqual(result["status"], "pending_review")
        self.assertEqual(result["candidate_codes"], ["021", "098"])

    def test_leaves_code_outside_roster_for_review(self):
        result = classify_ocr_detections(
            [([[]], "099", 0.96)],
            ["098"],
        )

        self.assertEqual(result["status"], "pending_review")

    def test_keeps_unreadable_photo_for_review(self):
        result = classify_ocr_detections([], ["098"])

        self.assertEqual(result["status"], "pending_review")
        self.assertEqual(result["candidate_codes"], [])

    def test_does_not_extract_digits_from_longer_numbers(self):
        result = classify_ocr_detections(
            [([[]], "20261019", 0.99)],
            ["019"],
        )

        self.assertEqual(result["candidate_codes"], [])
        self.assertEqual(result["status"], "pending_review")

    def test_invalid_image_is_saved_as_review_candidate(self):
        result = recognize_technician_code(b"not an image", ["098"])

        self.assertEqual(result["status"], "pending_review")
        self.assertEqual(result["ocr_error"], "UnidentifiedImageError")

    @patch("technician_photo_ocr.get_conn")
    def test_announcement_reconciles_confident_photo_posted_first(self, get_conn):
        connection = FakeConnection(
            [{"id": 12, "candidate_codes": "098", "ocr_confidence": 0.95}]
        )
        get_conn.return_value = connection

        matched = match_pending_technician_photos(
            1,
            "2026-10-23",
            "2026-10-24",
            ["098", "021"],
        )

        self.assertEqual(matched, 1)
        self.assertEqual(
            connection.fake_cursor.update_parameters[0],
            ("2026-10-24", "098", "matched", 12),
        )

    @patch("technician_photo_ocr.get_conn")
    def test_announcement_reconciles_labeled_plate_code_with_profile_numbers(
        self, get_conn
    ):
        connection = FakeConnection(
            [
                {
                    "id": 62,
                    "candidate_codes": "165,24,288,49",
                    "ocr_confidence": 0.96662,
                    "ocr_text": "工号:288\n年龄:24\n身高:165\n体重:49KG",
                }
            ]
        )
        get_conn.return_value = connection

        matched = match_pending_technician_photos(
            2,
            "2026-10-23",
            "2026-10-23",
            ["288", "286"],
        )

        self.assertEqual(matched, 1)
        self.assertEqual(
            connection.fake_cursor.update_parameters[0],
            ("2026-10-23", "288", "matched", 62),
        )


if __name__ == "__main__":
    unittest.main()
