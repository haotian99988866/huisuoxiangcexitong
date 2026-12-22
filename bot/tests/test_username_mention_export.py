from io import BytesIO
import unittest

from openpyxl import load_workbook

from username_mention_export import create_username_export


class UsernameMentionExportTests(unittest.TestCase):
    def test_extracts_and_deduplicates_visible_mentions_case_insensitively(self):
        export = {
            "messages": [
                {
                    "id": 10,
                    "type": "message",
                    "date": "2026-12-20T10:00:00",
                    "text": [
                        "卖家 ",
                        {"type": "mention", "text": "@SampleUser"},
                        " 联系 ",
                        {"type": "mention", "text": "@Another_1"},
                    ],
                    "text_entities": [
                        {"type": "mention", "text": "@SampleUser"},
                        {"type": "mention", "text": "@Another_1"},
                    ],
                },
                {
                    "id": 11,
                    "type": "message",
                    "date": "2026-12-21T11:00:00",
                    "text": "买家 @sampleuser，也可联系 @ThirdPerson",
                },
                {
                    "id": 12,
                    "type": "service",
                    "date": "2026-12-21T12:00:00",
                    "text": "不从服务消息收集 @IgnoredUser",
                },
            ],
        }

        result = create_username_export(export)
        self.assertEqual(result.unique_count, 3)
        self.assertEqual(result.occurrence_count, 4)
        self.assertEqual(
            result.copyable_list.getvalue().decode("utf-8"),
            "@Another_1\r\n@SampleUser\r\n@ThirdPerson\r\n",
        )

        workbook = load_workbook(BytesIO(result.file.getvalue()), read_only=True)
        summary = list(workbook["去重用户名"].iter_rows(values_only=True))
        details = list(workbook["提及明细"].iter_rows(values_only=True))
        self.assertEqual(summary[0], (
            "Telegram 用户名", "出现次数", "首次出现时间", "最近出现时间",
        ))
        self.assertEqual(
            {row[0]: (row[1], row[2], row[3]) for row in summary[1:]},
            {
                "@Another_1": (1, "2026-12-20T10:00:00", "2026-12-20T10:00:00"),
                "@SampleUser": (2, "2026-12-20T10:00:00", "2026-12-21T11:00:00"),
                "@ThirdPerson": (1, "2026-12-21T11:00:00", "2026-12-21T11:00:00"),
            },
        )
        self.assertEqual(len(details), 5)
        self.assertEqual(details[1], ("@SampleUser", "2026-12-20T10:00:00", 10))

    def test_preserves_entity_mentions_that_are_not_in_plain_text(self):
        result = create_username_export({
            "messages": [{
                "id": 20,
                "type": "message",
                "date": "2026-12-22T09:00:00",
                "text": "联系买家",
                "text_entities": [{"type": "mention", "text": "@HiddenUser"}],
            }],
        })
        self.assertEqual(result.unique_count, 1)
        self.assertEqual(result.occurrence_count, 1)

    def test_rejects_invalid_export_shape(self):
        with self.assertRaisesRegex(ValueError, "messages"):
            create_username_export({"messages": {}})


if __name__ == "__main__":
    unittest.main()
