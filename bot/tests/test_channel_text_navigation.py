import asyncio
import os
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pymysql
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
                         "西港导航     东南亚大事件\n\n"
                         "昊天机器人     联系昊天")
        self.assertIsInstance(entities[0], types.MessageEntityBold)
        self.assertEqual(entities[0].offset, nav.utf16_length(prefix))
        self.assertEqual(entities[0].length, nav.utf16_length(text.splitlines()[0]))
        links = entities[1:]
        self.assertEqual(len(links), 7)
        encoded = combined.encode("utf-16-le")
        for entity, (label, url) in zip(links, (item for row in nav.navigation_rows() for item in row)):
            self.assertEqual(encoded[entity.offset * 2:(entity.offset + entity.length) * 2].decode("utf-16-le"), label)
            self.assertEqual(entity.url, url)
        self.assertEqual(links[0].url, nav.button_rows()[1][0][1])
        self.assertEqual(links[2].url, nav.button_rows()[1][2][1])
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
        with patch.object(nav, "remaining_delay", return_value=0), patch.object(nav, "postpone") as postpone:
            with self.assertRaises(errors.FloodWaitError):
                await nav.request(operation)
        postpone.assert_called_once_with(85)

    async def test_worker_waits_between_jobs_not_between_read_and_edit(self):
        channel = MagicMock(spec=types.Channel)
        channel.id = -self.job["chat_id"] - 1000000000000
        channel.broadcast = True
        client = SimpleNamespace(
            connect=AsyncMock(), disconnect=AsyncMock(),
            is_user_authorized=AsyncMock(return_value=True),
            get_me=AsyncMock(return_value=SimpleNamespace(id=1, bot=True)),
            get_entity=AsyncMock(return_value=channel),
            is_connected=lambda: True)
        with patch.object(nav, "_client", return_value=client), \
                patch.object(nav, "recover_jobs"), \
                patch.object(nav, "claim", side_effect=[
                    {**self.job, "message_id": number} for number in range(42, 47)]) as claim, \
                patch.object(nav, "request", side_effect=immediate), \
                patch.object(nav, "process", AsyncMock()) as process, \
                patch.object(nav, "postpone") as postpone, \
                patch.object(nav.asyncio, "sleep", AsyncMock(side_effect=[
                    None, None, None, asyncio.CancelledError()])) as sleep, \
                patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "1:test"}):
            with self.assertRaises(asyncio.CancelledError):
                await nav.worker()
        self.assertEqual(process.await_count, 4)
        process.assert_any_await(client, channel, self.job)
        self.assertEqual([args.kwargs["prefer_recent"] for args in claim.call_args_list],
                         [True, True, True, False])
        self.assertEqual(postpone.call_count, 4)
        postpone.assert_called_with(3)
        self.assertEqual(sleep.await_count, 4)
        sleep.assert_awaited_with(3)
        client.disconnect.assert_awaited_once()


class NavigationDatabaseTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = nav.get_conn()
        cls.database = "test_text_nav_" + uuid.uuid4().hex[:16]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(
                host=cls.root.host, port=cls.root.port, user=cls.root.user,
                password=cls.root.password, database=cls.database, charset="utf8mb4",
                init_command="SET time_zone='+07:00'",
                cursorclass=pymysql.cursors.DictCursor)

        cls.connect = staticmethod(connect)
        patcher = patch.object(nav, "get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        nav.ensure_tables()

    @classmethod
    def cleanup_database(cls):
        with cls.root.cursor() as cur:
            cur.execute(f"DROP DATABASE `{cls.database}`")
        cls.root.close()

    def setUp(self):
        self.clock = 1000.0
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM channel_text_navigation_jobs")
                cur.execute("UPDATE channel_text_navigation_policy SET not_before=0")
            conn.commit()

    async def advance(self, seconds):
        self.clock += seconds

    async def test_consecutive_requests_do_not_add_fixed_request_wait(self):
        operation = AsyncMock()
        with patch.object(nav.time, "time", side_effect=lambda: self.clock), \
                patch.object(nav.asyncio, "sleep", side_effect=self.advance):
            await nav.request(operation)
            await nav.request(operation)
        self.assertLess(self.clock - 1000, 1)
        self.assertEqual(operation.await_count, 2)

    async def test_existing_wait_is_respected_without_extending_each_request(self):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE channel_text_navigation_policy SET not_before=1045")
            conn.commit()
        operation = AsyncMock()
        with patch.object(nav.time, "time", side_effect=lambda: self.clock), \
                patch.object(nav.asyncio, "sleep", side_effect=self.advance):
            await nav.request(operation)
        self.assertEqual(self.clock, 1045)
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT not_before FROM channel_text_navigation_policy WHERE id=1")
                self.assertEqual(cur.fetchone()["not_before"], 1045)

    async def test_recent_jobs_are_prioritized_without_dropping_backlog(self):
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO channel_text_navigation_jobs"
                            " (chat_id,message_id,created_at) VALUES"
                            " (1,1,CURRENT_TIMESTAMP - INTERVAL 6 MINUTE),"
                            " (1,2,CURRENT_TIMESTAMP - INTERVAL 1 MINUTE),"
                            " (1,3,CURRENT_TIMESTAMP - INTERVAL 1 MINUTE),"
                            " (1,4,CURRENT_TIMESTAMP - INTERVAL 1 MINUTE),"
                            " (1,5,CURRENT_TIMESTAMP - INTERVAL 1 MINUTE)")
                cur.execute("INSERT INTO channel_text_navigation_jobs"
                            " (chat_id,message_id,status) VALUES (1,6,'uncertain')")
            conn.commit()
        self.assertEqual([nav.claim()["message_id"] for _ in range(3)], [2, 3, 4])
        self.assertEqual(nav.claim(prefer_recent=False)["message_id"], 1)
        self.assertEqual(nav.claim()["message_id"], 5)
        self.assertIsNone(nav.claim())


if __name__ == "__main__":
    unittest.main()
