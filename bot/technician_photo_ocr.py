import io
import logging
import re
import threading
from datetime import datetime

import cv2
import numpy as np
import pymysql
import requests
from PIL import Image, ImageOps, UnidentifiedImageError
from rapidocr import RapidOCR

from db import get_conn
from image_hash import compute_hash, distance, SAME_IMAGE_DISTANCE
from duty_shift import SHIFT_VENUE_IDS, current_shift_window

logger = logging.getLogger(__name__)
MIN_OCR_CONFIDENCE = 0.7
_engine = None
_engine_lock = threading.Lock()
_code_pattern = re.compile(r"(?<!\d)(\d{2,3})(?!\d)")
_plate_code_pattern = re.compile(r"(?<!\d)(\d{2,4})(?!\d)")
_labeled_plate_code_pattern = re.compile(
    r"(?:工号|编号|名玺牌|日本|韩国|日韩|俄罗斯|"
    r"\d+\s*(?:号)?牌)\s*[:：]?\s*(\d{2,4})(?!\d)"
)
_labeled_photo_code_pattern = re.compile(r"^\s*(\d{1,2}[,.]\d{2,3}|\d{2,4})\s*$")
_technician_code_label_pattern = re.compile(
    r"(?:工号|编号|艺人|公主|佳丽|贵妃)"
)
_technician_categories = (
    "至尊",
    "佳丽",
    "车模",
    "皇贵妃",
    "皇后",
    "1牌",
    "3牌",
    "0牌",
    "豹子",
    "日韩",
)
_labeled_category_code_pattern = re.compile(
    r"^\s*(?:"
    + "|".join(re.escape(category) for category in _technician_categories)
    + r")\s*(\d{2,4})\s*$"
)
_dihao_category_code_pattern = re.compile(
    r"^\s*(?:艺人|公主|佳丽|贵妃)\s*[:：;；]?\s*(\d{2,4})\s*$"
)
_profile_patterns = {
    "technician_code": re.compile(r"^\s*(?:工号|编号)\s*[:：]?\s*(\d{2,4})(?!\d)"),
    "age": re.compile(r"^\s*年龄\s*[:：;；]?\s*(\d{1,2})(?:\s*岁)?"),
    "height": re.compile(
        r"^\s*身高\s*[:：;；]?\s*((?:1[.,]\d{2})|\d{2,3})(?:\s*cm)?",
        re.IGNORECASE,
    ),
    "bust": re.compile(
        r"^\s*胸围\s*[:：;；]?\s*(?:\d{2}\s*)?([A-D](?:\s*[\(（][^)\）]*[)\）]?)?)",
        re.IGNORECASE,
    ),
    "weight": re.compile(
        r"^\s*体重\s*[:：;；]?\s*(\d{2,3}\s*(?:kg|公斤|斤)?)",
        re.IGNORECASE,
    ),
    "origin": re.compile(r"^\s*(?:籍贯|产地)\s*[:：;；]?\s*(.+?)\s*$"),
}
_profile_metadata_line = re.compile(
    r"^\s*(?:名玺水汇|特技名玺|轻度收费|中度收费|重度收费|时间)\b"
)
_profile_poster_line = re.compile(
    r"^\s*(?:ALL ABOUT FASHION|FASHIONSTYLE|(?:0[789]|09)\s*[\"“]|"
    r"Gianni Versace|Marilyn Monroe|Oscar de la Renta|NOVEM(?:BER|EDED)\b|"
    r"Style is|Don't be|Don't make|but you decide|by the way|"
    r"and the way|what you want to express)",
    re.IGNORECASE,
)
_profile_feature_label = re.compile(r"^\s*(?:大)?(?:特色|特点)\s*[:：]?\s*(.*)$")


def _normalize_code(code):
    return str(int(code))


def extract_labeled_technician_code(ocr_text):
    lines = (ocr_text or "").splitlines()
    codes = []
    for index, line in enumerate(lines):
        if re.fullmatch(r"\s*韩国\s*0?8\s*", line):
            codes.append("韩国08")
            continue
        label_match = _technician_code_label_pattern.search(line)
        if label_match is None:
            continue

        value = line[label_match.end():].strip(" \t:：;；")
        if not value and index + 1 < len(lines):
            value = lines[index + 1]
        match = _labeled_photo_code_pattern.fullmatch(value)
        if match is None:
            match = _labeled_category_code_pattern.fullmatch(value)
        if match is None:
            match = _dihao_category_code_pattern.fullmatch(line.strip())
        if match:
            codes.append(re.sub(r"[,.]", "", match.group(1)))

    unique_codes = set(codes)
    return next(iter(unique_codes)) if len(unique_codes) == 1 else None


def extract_technician_category(ocr_text):
    text = ocr_text or ""
    matched_categories = [
        category
        for category in _technician_categories
        if category.casefold() in text.casefold()
    ]
    return matched_categories[0] if len(matched_categories) == 1 else None


def extract_technician_profile(ocr_texts, technician_code):
    profile = {"technician_code": technician_code}
    service_lines = []
    seen_service_lines = set()

    for text in ocr_texts:
        lines = (text or "").splitlines()
        origin_index = None
        feature_index = None
        for index, line in enumerate(lines):
            stripped_line = line.strip()
            field_line = stripped_line
            if (
                re.fullmatch(
                    r"(?:年龄|身高|胸围|体重|籍贯|产地)\s*[:：;；]?",
                    stripped_line,
                )
                and index + 1 < len(lines)
            ):
                field_line = f"{stripped_line} {lines[index + 1].strip()}"
            for field, pattern in _profile_patterns.items():
                match = pattern.search(field_line)
                if match and field not in profile:
                    value = match.group(1).strip()
                    if field == "height" and re.fullmatch(r"1[.,]\d{2}", value):
                        value = str(int(float(value.replace(",", ".")) * 100))
                    profile[field] = value
                if field == "origin" and match:
                    origin_index = index
            feature_match = _profile_feature_label.match(stripped_line)
            if feature_match and feature_index is None:
                feature_index = index
                feature_value = feature_match.group(1).strip()
                if feature_value and feature_value not in seen_service_lines:
                    seen_service_lines.add(feature_value)
                    service_lines.append(feature_value)

        if feature_index is not None:
            for line in lines[feature_index + 1:]:
                service_line = line.strip()
                if not service_line or _profile_poster_line.search(service_line):
                    break
                if _profile_metadata_line.search(service_line):
                    continue
                if service_line not in seen_service_lines:
                    seen_service_lines.add(service_line)
                    service_lines.append(service_line)
        elif origin_index is not None:
            for line in lines[origin_index + 1:]:
                service_line = line.strip()
                if not service_line or _profile_poster_line.search(service_line):
                    break
                if _profile_metadata_line.search(service_line):
                    continue
                if service_line not in seen_service_lines:
                    seen_service_lines.add(service_line)
                    service_lines.append(service_line)

    description = "\n".join(service_lines)
    return {
        **profile,
        "service_description": description[:2000],
    }


def _get_engine():
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = RapidOCR()
    return _engine


def classify_ocr_detections(detections, roster_codes, venue_id=None):
    candidates = {}
    labeled_candidates = {}
    recognized_text = []
    code_pattern = _plate_code_pattern if venue_id == 2 else _code_pattern
    for detection in detections or []:
        text = str(detection[1]).strip()
        confidence = float(detection[2])
        if text:
            recognized_text.append(text)
        if venue_id == 2:
            for code in _labeled_plate_code_pattern.findall(text):
                labeled_candidates[code] = max(
                    labeled_candidates.get(code, 0.0),
                    confidence,
                )
        for code in code_pattern.findall(text):
            candidates[code] = max(candidates.get(code, 0.0), confidence)

    if labeled_candidates:
        candidates = labeled_candidates

    ambiguous_dalang_label = False
    labeled_code = None
    text = "\n".join(recognized_text)
    # 凯迪/五象/帝豪海报常有「工号 / 至尊939」；优先标签，去掉身高体重噪声
    if venue_id in {1, 4, 5, 6}:
        labeled_code = extract_labeled_technician_code(text)
        if (
            venue_id == 1
            and labeled_code
            and not re.fullmatch(r"\d{2,3}", labeled_code)
        ):
            labeled_code = None
        if labeled_code:
            label_confidence = max(candidates.values(), default=0.0)
            if detections:
                label_confidence = max(
                    label_confidence,
                    max(
                        (
                            float(detection[2])
                            for detection in detections
                            if str(detection[1]).strip()
                        ),
                        default=0.0,
                    ),
                )
            candidates = {labeled_code: label_confidence}
        elif venue_id == 4:
            four_digit_codes = [
                code for code in _plate_code_pattern.findall(text) if len(code) == 4
            ]
            if four_digit_codes:
                ambiguous_dalang_label = True
                for code in four_digit_codes:
                    candidates.setdefault(code, 0.0)

    roster_by_normalized = {}
    for code in roster_codes:
        code = str(code).strip()
        if code:
            roster_by_normalized.setdefault(_normalize_code(code), set()).add(code)
    normalized_candidates = {_normalize_code(code) for code in candidates}
    roster_matches = normalized_candidates.intersection(roster_by_normalized)
    unique_roster_codes = (
        roster_by_normalized[next(iter(roster_matches))]
        if len(roster_matches) == 1
        else set()
    )
    matching_confidence = max(
        (
            confidence
            for code, confidence in candidates.items()
            if _normalize_code(code) in roster_matches
        ),
        default=0.0,
    )
    technician_code = None
    status = "pending_review"
    if (
        venue_id == 2
        and len(labeled_candidates) == 1
        and max(labeled_candidates.values()) >= MIN_OCR_CONFIDENCE
    ):
        technician_code = next(iter(labeled_candidates))
        status = "matched"
    elif (
        venue_id == 1
        and labeled_code
        and len(normalized_candidates) == 1
        and max(candidates.values(), default=0.0) >= MIN_OCR_CONFIDENCE
    ):
        technician_code = labeled_code
        status = "matched"
    elif (
        not ambiguous_dalang_label
        and len(normalized_candidates) == 1
        and len(roster_matches) == 1
        and len(unique_roster_codes) == 1
        and matching_confidence >= MIN_OCR_CONFIDENCE
    ):
        technician_code = next(iter(unique_roster_codes))
        status = "matched"
    elif (
        venue_id in {4, 5, 6}
        and labeled_code
        and not roster_by_normalized
        and not ambiguous_dalang_label
        and len(normalized_candidates) == 1
        and max(candidates.values(), default=0.0) >= MIN_OCR_CONFIDENCE
    ):
        # 无文字出勤名单时：明确工号标签仍可 matched，供本班相册展示
        technician_code = labeled_code
        status = "matched"

    return {
        "ocr_text": "\n".join(recognized_text),
        "candidate_codes": sorted(candidates),
        "ocr_confidence": max(candidates.values(), default=None),
        "ocr_error": None,
        "technician_code": technician_code,
        "status": status,
    }


def _massage_badge_crop(image):
    height, width = image.shape[:2]
    rgb = image.astype(np.int16)
    red = rgb[:, :, 0]
    mask = ((red > 150) & (red * 5 > rgb[:, :, 1] * 8)
            & (red * 5 > rgb[:, :, 2] * 8)).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    if count < 2:
        return None
    order = np.argsort(stats[1:, cv2.CC_STAT_AREA])[::-1] + 1
    index = int(order[0])
    x, y, badge_width, badge_height, area = (int(value) for value in stats[index])
    if (len(order) > 1 and stats[order[1], cv2.CC_STAT_AREA] >= area * 0.5):
        return None
    if (not 0.02 <= area / (width * height) <= 0.25
            or not 1.1 <= badge_width / badge_height <= 1.4
            or not 0.58 <= area / (badge_width * badge_height) <= 0.8):
        return None
    component = (labels[y:y + badge_height, x:x + badge_width] == index).astype(np.uint8)
    component = cv2.resize(component, (100, 100), interpolation=cv2.INTER_NEAREST)
    if (component[2:10, 15:40].mean() < 0.6
            or component[2:10, 60:85].mean() < 0.6
            or component[0:8, 45:55].mean() > 0.2
            or component[90:98, 45:55].mean() < 0.6
            or component[90:98, 0:30].mean() > 0.1
            or component[90:98, 70:100].mean() > 0.1):
        return None
    padding = int(max(badge_width, badge_height) * 0.12)
    return image[max(0, y - padding):min(height, y + badge_height + padding),
                 max(0, x - padding):min(width, x + badge_width + padding)]


def recognize_technician_code(image_bytes, roster_codes, venue_id=None):
    try:
        with Image.open(io.BytesIO(image_bytes)) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            image_array = np.asarray(image)
        engine = _get_engine()
        output = engine(image_array, use_cls=False) if venue_id == 1 else engine(image_array)
        texts = output.txts if output.txts is not None else []
        scores = output.scores if output.scores is not None else []
        detections = [
            (None, text, confidence)
            for text, confidence in zip(texts, scores)
        ]
        result = classify_ocr_detections(detections, roster_codes, venue_id)
        if venue_id == 1:
            badge = _massage_badge_crop(image_array)
            if badge is not None:
                badge_output = engine(badge, use_cls=False)
                badge_texts = badge_output.txts if badge_output.txts is not None else []
                badge_scores = badge_output.scores if badge_output.scores is not None else []
                badge_result = classify_ocr_detections(
                    [(None, text, confidence) for text, confidence in zip(badge_texts, badge_scores)],
                    roster_codes,
                    venue_id,
                )
                badge_codes = badge_result["candidate_codes"]
                explicit = extract_labeled_technician_code(result["ocr_text"])
                explicit_valid = bool(explicit and re.fullmatch(r"\d{2,3}", explicit))
                valid_badge = (len(badge_codes) == 1 and badge_result["ocr_confidence"] is not None
                        and badge_result["ocr_confidence"] >= MIN_OCR_CONFIDENCE
                        and any(line.strip() == badge_codes[0]
                                for line in badge_result["ocr_text"].splitlines()))
                if valid_badge and explicit_valid:
                    if _normalize_code(explicit) != _normalize_code(badge_codes[0]):
                        result.update(
                            candidate_codes=sorted({explicit, badge_codes[0]}),
                            technician_code=None,
                            status="pending_review",
                            ocr_error="BadgeConflict",
                        )
                        return result
                if (valid_badge and
                        (explicit_valid or not _technician_code_label_pattern.search(result["ocr_text"]))):
                    return badge_result
            oriented = engine(image_array, use_cls=True)
            oriented_texts = oriented.txts if oriented.txts is not None else []
            oriented_scores = oriented.scores if oriented.scores is not None else []
            oriented_detections = [
                (None, text, confidence)
                for text, confidence in zip(oriented_texts, oriented_scores)
            ]
            alternative = classify_ocr_detections(oriented_detections, roster_codes, venue_id)
            if set(result["candidate_codes"]) != set(alternative["candidate_codes"]):
                result.update(
                    candidate_codes=sorted(
                        set(result["candidate_codes"]) | set(alternative["candidate_codes"])
                    ),
                    technician_code=None,
                    status="pending_review",
                    ocr_error="OrientationConflict",
                )
        return result
    except (
        UnidentifiedImageError,
        OSError,
        RuntimeError,
        cv2.error,
        ValueError,
        requests.RequestException,
    ) as exc:
        logger.error("Local OCR failed (%s)", type(exc).__name__)
        return {
            **classify_ocr_detections([], roster_codes, venue_id),
            "ocr_error": type(exc).__name__,
        }

def _massage_archive_match(recognition, image_hash, published_at):
    candidates = recognition["candidate_codes"]
    if (recognition["status"] != "pending_review" or len(candidates) != 1
            or recognition.get("ocr_error")
            or recognition["ocr_confidence"] is None
            or recognition["ocr_confidence"] < MIN_OCR_CONFIDENCE):
        return None
    text = recognition["ocr_text"] or ""
    if re.search(r"年龄|身高|体重|胸围|岁", text):
        return None
    if not any(line.strip() == candidates[0] for line in text.splitlines()):
        return None
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT m.id,m.code,m.active_from,m.ended_at,m.deleted_at,m.blocked,
                       slot.staff_id AS current_staff_id,p.image_hash
                FROM staff_members m
                LEFT JOIN staff_slots slot ON slot.staff_id=m.id
                    AND slot.venue_id=m.venue_id AND slot.code=m.code
                LEFT JOIN staff_photos p ON p.staff_id=m.id AND p.image_hash IS NOT NULL
                WHERE m.venue_id=1
                """,
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    numeric = _normalize_code(candidates[0])
    code_rows = [row for row in rows
                 if re.fullmatch(r"\d{2,3}", row["code"])
                 and _normalize_code(row["code"]) == numeric]
    active = {row["id"]: row["code"] for row in code_rows
              if row["current_staff_id"] == row["id"]
              and row["active_from"] <= published_at and row["ended_at"] is None
              and row["deleted_at"] is None and not row["blocked"]}
    if len(active) > 1 or (code_rows and not active):
        return None
    matching_images = {row["id"] for row in rows if image_hash and row["image_hash"]
                       and distance(image_hash, row["image_hash"]) <= SAME_IMAGE_DISTANCE}
    if matching_images and matching_images != set(active):
        return None
    return next(iter(active.values())) if active else candidates[0]


def save_technician_photo(
    venue_id: int,
    channel_id: str,
    msg_id: int,
    file_id: str,
    image_bytes: bytes,
    photo_date,
    published_at: datetime | None = None,
    detections=None,
    labeled_code=None,
):
    published_at = published_at or datetime.now()
    conn = get_conn()
    cur = None
    shift_start = None
    try:
        cur = conn.cursor()
        if venue_id in SHIFT_VENUE_IDS:
            shift_start, shift_end, shift = current_shift_window(published_at)
            shift_guard = ""
            params = (venue_id, shift_start, shift_end)
            if venue_id == 2:
                shift_guard = " AND duty_date = %s AND duty_shift = %s"
                params += (shift_start.date(), shift)
            cur.execute(
                f"""
                SELECT duty_date, technician_codes, attendance_origin
                FROM attendance_daily
                WHERE venue_id = %s AND created_at >= %s AND created_at < %s
                {shift_guard}
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                params,
            )
        else:
            cur.execute(
                """
                SELECT duty_date, technician_codes
                FROM attendance_daily
                WHERE venue_id = %s AND (duty_date = %s OR DATE(created_at) = %s)
                ORDER BY (duty_date = %s) DESC, created_at DESC
                LIMIT 1
                """,
                (venue_id, photo_date, photo_date, photo_date),
            )
        attendance = cur.fetchone()
    finally:
        if cur is not None:
            cur.close()
        conn.close()

    roster_codes = []
    duty_date = (
        shift_start.date()
        if venue_id in {1, 2} and shift_start
        else photo_date
    )
    if attendance:
        duty_date = attendance["duty_date"]
        if venue_id != 1 or attendance.get("attendance_origin") != "photo":
            roster_codes = [
                code.strip()
                for code in (attendance["technician_codes"] or "").split(",")
                if code.strip()
            ]

    recognition = (
        classify_ocr_detections(detections, roster_codes, venue_id)
        if detections is not None
        else recognize_technician_code(image_bytes, roster_codes, venue_id)
    )
    if (
        venue_id == 1
        and labeled_code
        and re.fullmatch(r"\d{2,3}", str(labeled_code).strip())
    ):
        labeled_code = str(labeled_code).strip()
        recognized_code = recognition["technician_code"]
        candidates = recognition["candidate_codes"]
        confidence = recognition["ocr_confidence"]
        conflict = (
            recognition["ocr_error"] in {"BadgeConflict", "OrientationConflict"}
            or (recognized_code is not None
                and _normalize_code(recognized_code) != _normalize_code(labeled_code))
            or (len(candidates) == 1 and confidence is not None
                and confidence >= MIN_OCR_CONFIDENCE
                and _normalize_code(candidates[0]) != _normalize_code(labeled_code))
        )
        recognition = {
            **recognition,
            "candidate_codes": sorted(set(candidates) | {labeled_code}),
            "technician_code": None if conflict else recognized_code or labeled_code,
            "status": "pending_review" if conflict else "matched",
            "ocr_error": recognition["ocr_error"] or ("CaptionConflict" if conflict else None),
        }
    if venue_id == 2 and labeled_code and re.fullmatch(
        r"\d{2,4}", str(labeled_code).strip()
    ):
        labeled_code = str(labeled_code).strip()
        recognized_code = recognition["technician_code"]
        if recognized_code is None or _normalize_code(recognized_code) == _normalize_code(
            labeled_code
        ):
            recognition = {
                **recognition,
                "candidate_codes": sorted(
                    set(recognition["candidate_codes"]) | {labeled_code}
                ),
                "technician_code": labeled_code,
                "status": "matched",
            }
        else:
            recognition = {
                **recognition,
                "candidate_codes": sorted(
                    set(recognition["candidate_codes"])
                    | {labeled_code, recognized_code}
                ),
                "technician_code": None,
                "status": "pending_review",
            }
    image_hash = compute_hash(image_bytes)
    if (venue_id == 1 and not labeled_code
            and (not attendance or attendance.get("attendance_origin") == "photo")):
        archive_code = _massage_archive_match(recognition, image_hash, published_at)
        if archive_code:
            recognition = {**recognition, "technician_code": archive_code, "status": "matched"}

    # 无候选工号的待核对图多为广告/风景，不入库，减轻人工核对负担
    if (
        recognition["status"] == "pending_review"
        and not recognition["candidate_codes"]
        and not recognition["ocr_error"]
    ):
        logger.info(
            "跳过无候选工号照片 venue_id=%s channel=%s msg=%s",
            venue_id,
            channel_id,
            msg_id,
        )
        return {
            "id": None,
            "duty_date": duty_date,
            "skipped": True,
            **recognition,
        }

    conn = get_conn()
    cur = None
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO technician_photos (
                venue_id, duty_date, technician_code, file_id, channel_id, msg_id,
                ocr_text, candidate_codes, ocr_confidence, ocr_error, status, image_hash, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)
            """,
            (
                venue_id,
                duty_date,
                recognition["technician_code"],
                file_id,
                channel_id,
                msg_id,
                recognition["ocr_text"],
                ",".join(recognition["candidate_codes"]),
                recognition["ocr_confidence"],
                recognition["ocr_error"],
                recognition["status"],
                image_hash,
                published_at,
            ),
        )
        photo_id = cur.lastrowid
        conn.commit()
        return {
            "id": photo_id,
            "duty_date": duty_date,
            "image_hash": image_hash,
            **recognition,
        }
    except pymysql.MySQLError:
        conn.rollback()
        raise
    finally:
        if cur is not None:
            cur.close()
        conn.close()


def match_pending_technician_photos(
    venue_id: int, photo_date, duty_date, roster_codes
):
    roster_by_normalized = {}
    for code in roster_codes:
        code = str(code).strip()
        if code:
            roster_by_normalized.setdefault(_normalize_code(code), set()).add(code)
    if not roster_by_normalized:
        return 0

    conn = get_conn()
    cur = None
    matched_count = 0
    try:
        cur = conn.cursor()
        if venue_id in SHIFT_VENUE_IDS:
            shift_start, shift_end, _ = current_shift_window()
            cur.execute(
                """
                SELECT id, candidate_codes, ocr_confidence, ocr_text, ocr_error
                FROM technician_photos
                WHERE venue_id = %s AND status = 'pending_review'
                      AND created_at >= %s AND created_at < %s
                FOR UPDATE
                """,
                (venue_id, shift_start, shift_end),
            )
        else:
            cur.execute(
                """
                SELECT id, candidate_codes, ocr_confidence, ocr_text, ocr_error
                FROM technician_photos
                WHERE venue_id = %s AND duty_date = %s
                      AND status = 'pending_review'
                FOR UPDATE
                """,
                (venue_id, photo_date),
            )
        for photo in cur.fetchall():
            if venue_id == 1 and photo.get("ocr_error") in {"OrientationConflict", "BadgeConflict"}:
                continue
            candidates = [
                code for code in (photo["candidate_codes"] or "").split(",") if code
            ]
            if venue_id == 2:
                labeled_candidates = _labeled_plate_code_pattern.findall(
                    photo["ocr_text"] or ""
                )
                if labeled_candidates:
                    candidates = list(dict.fromkeys(labeled_candidates))
            elif venue_id in {4, 5, 6}:
                labeled = extract_labeled_technician_code(photo["ocr_text"] or "")
                if labeled:
                    candidates = [labeled]
            technician_code = None
            normalized_candidates = {_normalize_code(code) for code in candidates}
            roster_matches = normalized_candidates.intersection(roster_by_normalized)
            if (
                len(normalized_candidates) == 1
                and len(roster_matches) == 1
                and len(roster_by_normalized[next(iter(roster_matches))]) == 1
                and photo["ocr_confidence"] is not None
                and float(photo["ocr_confidence"]) >= MIN_OCR_CONFIDENCE
            ):
                technician_code = next(
                    iter(roster_by_normalized[next(iter(roster_matches))])
                )

            cur.execute(
                """
                UPDATE technician_photos
                SET duty_date = %s, technician_code = %s, status = %s
                WHERE id = %s AND status = 'pending_review'
                """,
                (
                    duty_date,
                    technician_code,
                    "matched" if technician_code else "pending_review",
                    photo["id"],
                ),
            )
            if cur.rowcount and technician_code is not None:
                matched_count += 1
        conn.commit()
        return matched_count
    except pymysql.MySQLError:
        conn.rollback()
        raise
    finally:
        if cur is not None:
            cur.close()
        conn.close()


def rematch_pending_by_labeled_code(venue_ids=(4, 5, 6)):
    """把已有 pending 中带明确工号标签的照片升为 matched（不依赖出勤名单）。"""
    venue_ids = tuple(int(v) for v in venue_ids)
    if not venue_ids:
        return 0
    conn = get_conn()
    cur = None
    matched_count = 0
    try:
        cur = conn.cursor()
        placeholders = ",".join(["%s"] * len(venue_ids))
        cur.execute(
            f"""
            SELECT id, venue_id, ocr_text, ocr_confidence, candidate_codes
            FROM technician_photos
            WHERE venue_id IN ({placeholders}) AND status = 'pending_review'
            FOR UPDATE
            """,
            venue_ids,
        )
        for photo in cur.fetchall():
            labeled = extract_labeled_technician_code(photo["ocr_text"] or "")
            if not labeled:
                continue
            confidence = photo["ocr_confidence"]
            if confidence is not None and float(confidence) < MIN_OCR_CONFIDENCE:
                continue
            cur.execute(
                """
                UPDATE technician_photos
                SET technician_code = %s,
                    candidate_codes = %s,
                    status = 'matched'
                WHERE id = %s AND status = 'pending_review'
                """,
                (labeled, labeled, photo["id"]),
            )
            if cur.rowcount:
                matched_count += 1
        conn.commit()
        return matched_count
    except pymysql.MySQLError:
        conn.rollback()
        raise
    finally:
        if cur is not None:
            cur.close()
        conn.close()


def review_pending_photo(photo_id: int, technician_code: str, *, require_roster=True):
    """人工确认待核对照片。

    require_roster=True：工号须出现在该日出勤名单（默认）。
    require_roster=False：不校验名单，直接 matched 以便写入人员档案
    （名玺日韩专场等名单外工号）。
    """
    code = str(technician_code or "").strip()
    if not re.fullmatch(r"\d{1,4}", code):
        raise ValueError("Technician code must contain 1 to 4 digits")

    conn = get_conn()
    cur = None
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT venue_id, duty_date, status
            FROM technician_photos
            WHERE id = %s
            FOR UPDATE
            """,
            (photo_id,),
        )
        photo = cur.fetchone()
        if photo is None or photo["status"] != "pending_review":
            return False

        if require_roster:
            cur.execute(
                """
                SELECT technician_codes
                FROM attendance_daily
                WHERE venue_id = %s AND duty_date = %s
                ORDER BY FIELD(duty_shift, '晚班', '早班'), created_at DESC
                LIMIT 1
                """,
                (photo["venue_id"], photo["duty_date"]),
            )
            attendance = cur.fetchone()
            roster_codes = {
                item.strip()
                for item in (attendance["technician_codes"] if attendance else "").split(",")
                if item.strip()
            }
            matching_roster_codes = {
                item for item in roster_codes
                if _normalize_code(item) == _normalize_code(code)
            }
            if len(matching_roster_codes) != 1:
                raise ValueError("Technician code is not in that attendance roster")
            code = next(iter(matching_roster_codes))

        cur.execute(
            """
            UPDATE technician_photos
            SET technician_code = %s, status = 'matched', reviewed_at = CURRENT_TIMESTAMP
            WHERE id = %s AND status = 'pending_review'
            """,
            (code, photo_id),
        )
        conn.commit()
        return cur.rowcount == 1
    except (pymysql.MySQLError, ValueError):
        conn.rollback()
        raise
    finally:
        if cur is not None:
            cur.close()
        conn.close()
