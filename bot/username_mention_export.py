import re
from collections import Counter
from dataclasses import dataclass
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill


USERNAME_PATTERN = re.compile(r"(?<![A-Za-z0-9_])@[A-Za-z0-9_]{5,32}(?![A-Za-z0-9_])")
MENTION_ENTITY_PATTERN = re.compile(r"@[A-Za-z0-9_]{1,32}\Z")
DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\Z")


@dataclass
class UsernameExport:
    file: BytesIO
    copyable_list: BytesIO
    unique_count: int
    occurrence_count: int


def _message_text(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts = []
    for part in value:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            parts.append(part["text"])
    return "".join(parts)


def _mention_entities(message):
    entities = message.get("text_entities")
    if not isinstance(entities, list) or not any(
        isinstance(entity, dict) and entity.get("type") == "mention"
        for entity in entities
    ):
        text = message.get("text")
        entities = text if isinstance(text, list) else []
    return [
        entity["text"]
        for entity in entities
        if isinstance(entity, dict)
        and entity.get("type") == "mention"
        and isinstance(entity.get("text"), str)
        and MENTION_ENTITY_PATTERN.fullmatch(entity["text"])
    ]


def _message_id(message):
    value = message.get("id")
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def _message_date(message):
    value = message.get("date")
    return value if isinstance(value, str) and DATE_PATTERN.fullmatch(value) else ""


def _format_workbook(summary_rows, detail_rows):
    workbook = Workbook()
    summary = workbook.active
    summary.title = "去重用户名"
    details = workbook.create_sheet("提及明细")

    header_fill = PatternFill(fill_type="solid", fgColor="E8DCC8")
    header_font = Font(bold=True, color="493A2B")
    for sheet, headers in (
        (summary, ["Telegram 用户名", "出现次数", "首次出现时间", "最近出现时间"]),
        (details, ["Telegram 用户名", "出现时间", "频道消息编号"]),
    ):
        sheet.append(headers)
        sheet.freeze_panes = "A2"
        sheet.sheet_view.showGridLines = False
        for cell in sheet[1]:
            cell.fill = header_fill
            cell.font = header_font

    for row in summary_rows:
        summary.append([
            row["username"],
            row["count"],
            row["first_date"],
            row["last_date"],
        ])
    for row in detail_rows:
        details.append([
            row["username"],
            row["date"],
            row["message_id"],
        ])

    summary.column_dimensions["A"].width = 28
    summary.column_dimensions["B"].width = 14
    summary.column_dimensions["C"].width = 24
    summary.column_dimensions["D"].width = 24
    details.column_dimensions["A"].width = 28
    details.column_dimensions["B"].width = 24
    details.column_dimensions["C"].width = 18
    for sheet in (summary, details):
        if sheet.max_row > 1:
            sheet.auto_filter.ref = sheet.dimensions

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


def create_username_export(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
        raise ValueError("JSON 文件不包含有效的 messages 消息列表")

    summary_by_username = {}
    detail_rows = []

    for message in payload["messages"]:
        if not isinstance(message, dict) or message.get("type") != "message":
            continue

        text_matches = USERNAME_PATTERN.findall(_message_text(message.get("text")))
        entity_matches = _mention_entities(message)
        text_counts = Counter(value.casefold() for value in text_matches)
        entity_counts = Counter(value.casefold() for value in entity_matches)
        mentions = list(text_matches)

        for username in entity_matches:
            key = username.casefold()
            if entity_counts[key] > text_counts[key]:
                mentions.append(username)
                entity_counts[key] -= 1

        message_id = _message_id(message)
        date = _message_date(message)
        for username in mentions:
            key = username.casefold()
            row = summary_by_username.get(key)
            if row is None:
                row = {
                    "username": username,
                    "count": 0,
                    "first_date": date,
                    "last_date": date,
                }
                summary_by_username[key] = row
            row["count"] += 1
            if date:
                if not row["first_date"] or date < row["first_date"]:
                    row["first_date"] = date
                if not row["last_date"] or date > row["last_date"]:
                    row["last_date"] = date
            detail_rows.append({
                "username": row["username"],
                "date": date,
                "message_id": message_id if message_id is not None else "",
            })

    if len(detail_rows) > 1_048_575:
        raise ValueError("提及记录超过单个 Excel 工作表可保存的行数")

    summary_rows = sorted(
        summary_by_username.values(),
        key=lambda row: row["username"].casefold(),
    )
    copyable_list = BytesIO(
        ("\r\n".join(row["username"] for row in summary_rows) + ("\r\n" if summary_rows else ""))
        .encode("utf-8")
    )
    return UsernameExport(
        file=_format_workbook(summary_rows, detail_rows),
        copyable_list=copyable_list,
        unique_count=len(summary_rows),
        occurrence_count=len(detail_rows),
    )
