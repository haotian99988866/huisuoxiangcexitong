import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from telethon import errors, types

import channel_text_navigation as nav


def message(text, *, media=None, entities=None, markup=None):
    value = MagicMock(spec=types.Message)
    value.id = 42
    value.message = text
    value.media = media
    value.entities = entities or []
    value.reply_markup = markup
    value.photo = None
    value.document = None
    return value


async def immediate(operation):
    return await operation()


class NavigationTests(unittest.TestCase):
    def test_footer_has_prompt_three_rows_and_correct_utf16_links_after_emoji(self):
        prefix = "说明😀\n\n"
        text, entities = nav.footer(nav.utf16_length(prefix))
        combined = prefix + text
        self.assertEqual(text, "👇 点击下方文字，立即进入\n\n"
                         "西港外送     福利专区     西港会所\n\n"
                         "娱乐导航     东南亚大事件（无广告版）\n\n"
                         "昊天机器人助理     联系昊天")
        self.assertIsInstance(entities[0], types.MessageEntityBold)
        self.assertEqual(entities[0].offset, nav.utf16_length(prefix))
        self.assertEqual(entities[0].length, nav.utf16_length(text.splitlines()[0]))
        links = entities[1:]
        self.assertEqual(len(links), 7)
        encoded = combined.encode("utf-16-le")
        for entity, (label, url) in zip(links, (item for row in nav.ROWS for item in row)):
            self.assertEqual(encoded[entity.offset * 2:(entity.offset + entity.length) * 2].decode("utf-16-le"), label)
            self.assertEqual(entity.url, url)
        self.assertEqual(links[0].url, nav.BUTTON_ROWS[1][0][1])
        self.assertEqual(links[2].url, nav.BUTTON_ROWS[1][2][1])
        self.assertEqual(links[3].url, "https://t.me/haotianyl99988866")

    def test_only_selected_channels_with_text_or_caption_are_accepted(self):
        chat = SimpleNamespace(id=next(iter(nav.CHANNELS)))
        for text, caption, expected in (("正文", None, True), (None, "说明", True),
                                         (None, "", False), ("  ", None, False)):
            post = SimpleNamespace(chat=chat, text=text, caption=caption)
            self.assertEqual(nav.accepts(post), expected)
        post = SimpleNamespace(chat=SimpleNamespace(id=-1), text="正文", caption=None)
        self.assertFalse(nav.accepts(post))

    def test_old_channel_posts_are_not_enqueued(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"enabled_at": 200}
        post = SimpleNamespace(chat=SimpleNamespace(id=next(iter(nav.CHANNELS))), message_id=1, date=199)
        with patch.object(nav, "get_conn", return_value=conn):
            nav.enqueue(post)
        self.assertEqual(cur.execute.call_count, 1)


class NavigationProcessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.job = {"chat_id": next(iter(nav.CHANNELS)), "message_id": 42}
        self.channel = object()

    async def test_caption_preserves_original_entities_and_buttons(self):
        old_entity = types.MessageEntityBold(offset=0, length=4)
        markup = types.ReplyInlineMarkup(rows=[])
        before = message("说明😀", media=object(), entities=[old_entity], markup=markup)
        before.photo = SimpleNamespace(id=7)
        updated_text = before.message + "\n\n" + nav.footer()[0]
        after = message(updated_text, media=before.media, entities=[
            old_entity, *nav.footer(nav.utf16_length(before.message) + 2)[1]], markup=markup)
        after.photo = SimpleNamespace(id=7)
        client = SimpleNamespace(get_messages=AsyncMock(return_value=before),
                                 edit_message=AsyncMock(return_value=after),
                                 send_message=AsyncMock())
        with patch.object(nav, "request", side_effect=immediate), patch.object(nav, "update") as update:
            await nav.process(client, self.channel, self.job)
        self.assertEqual([call.args[1] for call in update.call_args_list], ["sending", "sent"])
        self.assertEqual(client.edit_message.call_args.kwargs["buttons"], markup)
        self.assertEqual(client.edit_message.call_args.kwargs["formatting_entities"][0], old_entity)
        client.send_message.assert_not_awaited()

    async def test_caption_over_limit_sends_separate_text_without_edit(self):
        suffix, links = nav.footer()
        body = "文" * (1024 - nav.utf16_length(suffix) - 1)
        before = message(body, media=object())
        after = message(suffix, entities=links)
        after.id = 43
        client = SimpleNamespace(get_messages=AsyncMock(return_value=before),
                                 edit_message=AsyncMock(), send_message=AsyncMock(return_value=after))
        with patch.object(nav, "request", side_effect=immediate), patch.object(nav, "update") as update:
            await nav.process(client, self.channel, self.job)
        client.edit_message.assert_not_awaited()
        self.assertEqual(client.send_message.call_args.args[1], suffix)
        self.assertEqual(update.call_args.kwargs["result_id"], 43)

    async def test_exact_caption_limit_edits_original(self):
        suffix, _ = nav.footer()
        body = "文" * (1024 - nav.utf16_length(suffix) - 2)
        before = message(body, media=object())
        after = message(body + "\n\n" + suffix, media=before.media,
                        entities=nav.footer(nav.utf16_length(body) + 2)[1])
        client = SimpleNamespace(get_messages=AsyncMock(return_value=before),
                                 edit_message=AsyncMock(return_value=after), send_message=AsyncMock())
        with patch.object(nav, "request", side_effect=immediate), patch.object(nav, "update") as update:
            await nav.process(client, self.channel, self.job)
        client.edit_message.assert_awaited_once()
        client.send_message.assert_not_awaited()
        self.assertEqual(update.call_args.args[1], "sent")

    async def test_uncertain_edit_is_not_retried(self):
        before = message("正文", media=object())
        client = SimpleNamespace(get_messages=AsyncMock(return_value=before),
                                 edit_message=AsyncMock(side_effect=asyncio.TimeoutError()),
                                 send_message=AsyncMock())
        with patch.object(nav, "request", side_effect=immediate), patch.object(nav, "update") as update:
            await nav.process(client, self.channel, self.job)
        self.assertEqual(update.call_args.args[1], "uncertain")
        client.edit_message.assert_awaited_once()
        client.send_message.assert_not_awaited()

    async def test_changed_buttons_mark_edit_uncertain(self):
        before = message("正文", media=object(), markup=types.ReplyInlineMarkup(rows=[]))
        after = message("正文\n\n" + nav.footer()[0], media=before.media,
                        entities=nav.footer(nav.utf16_length("正文") + 2)[1])
        client = SimpleNamespace(get_messages=AsyncMock(return_value=before),
                                 edit_message=AsyncMock(return_value=after))
        with patch.object(nav, "request", side_effect=immediate), patch.object(nav, "update") as update:
            await nav.process(client, self.channel, self.job)
        self.assertEqual(update.call_args.args[1], "uncertain")

    async def test_missing_bold_prompt_marks_edit_uncertain(self):
        before = message("正文")
        entities = nav.footer(nav.utf16_length("正文") + 2)[1]
        after = message("正文\n\n" + nav.footer()[0], entities=entities[1:])
        client = SimpleNamespace(get_messages=AsyncMock(return_value=before),
                                 edit_message=AsyncMock(return_value=after))
        with patch.object(nav, "request", side_effect=immediate), patch.object(nav, "update") as update:
            await nav.process(client, self.channel, self.job)
        self.assertEqual(update.call_args.args[1], "uncertain")

    async def test_edit_response_for_another_message_is_uncertain(self):
        before = message("正文")
        after = message("正文\n\n" + nav.footer()[0],
                        entities=nav.footer(nav.utf16_length("正文") + 2)[1])
        after.id = 43
        client = SimpleNamespace(get_messages=AsyncMock(return_value=before),
                                 edit_message=AsyncMock(return_value=after))
        with patch.object(nav, "request", side_effect=immediate), patch.object(nav, "update") as update:
            await nav.process(client, self.channel, self.job)
        self.assertEqual(update.call_args.args[1], "uncertain")

    async def test_rate_limit_is_persisted_with_extra_wait(self):
        operation = AsyncMock(side_effect=errors.FloodWaitError(None, capture=25))
        with patch.object(nav, "reserve", return_value=0), patch.object(nav, "postpone") as postpone:
            with self.assertRaises(errors.FloodWaitError):
                await nav.request(operation)
        postpone.assert_called_once_with(85)


if __name__ == "__main__":
    unittest.main()
