import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock

from telethon import types

import channel_clone as clone


def message(mid, text="", *, media=None, grouped_id=None, reply_to=None, age=30):
    return SimpleNamespace(
        id=mid, message=text, media=media, grouped_id=grouped_id, reply_to=reply_to,
        entities=[], noforwards=False, action=None, photo=None, video=None, gif=None,
        document=None, date=datetime.now(timezone.utc) - timedelta(seconds=age),
    )


class ChannelCloneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = clone.CloneStore(Path(temporary.name) / "clone.sqlite3")
        self.addCleanup(self.store.close)
        self.store.request = self.request
        self.route = clone.ROUTES[0]
        self.source = SimpleNamespace(id=clone.NEWS_SOURCE_ID)
        self.target = SimpleNamespace(id=clone.NEWS_TARGET_ID)

    async def request(self, operation):
        return await operation()

    async def test_live_cursor_starts_at_latest_and_skips_history(self):
        latest = message(80)
        reader = SimpleNamespace(
            get_entity=AsyncMock(return_value=SimpleNamespace(
                id=clone.NEWS_SOURCE_ID, broadcast=True, megagroup=False, noforwards=False)),
            get_messages=AsyncMock(return_value=[latest]),
        )
        bot = SimpleNamespace(
            get_entity=AsyncMock(return_value=SimpleNamespace(
                id=clone.NEWS_TARGET_ID, broadcast=False, megagroup=True)),
            get_me=AsyncMock(return_value=SimpleNamespace(id=1)),
            get_permissions=AsyncMock(return_value=SimpleNamespace(is_admin=True)),
        )
        source, target = await clone.resolve_route(reader, bot, self.route, self.store)
        self.assertEqual(source.id, clone.NEWS_SOURCE_ID)
        self.assertEqual(target.id, clone.NEWS_TARGET_ID)
        state = self.store.cursor(clone.NEWS_SOURCE_ID)
        self.assertEqual((state["boundary"], state["history"], state["live"], state["complete"]),
                         (80, 80, 80, 1))
        await clone.resolve_route(reader, bot, self.route, self.store)
        self.assertEqual(self.store.cursor(clone.NEWS_SOURCE_ID)["live"], 80)

    def button_labels(self, buttons):
        return [[button.text for button in row] for row in buttons]

    def button_urls(self, buttons):
        return [button.type.url for row in buttons for button in row]

    async def test_text_is_copied_with_destination_buttons(self):
        self.store.enqueue(clone.NEWS_SOURCE_ID, self.route["queue"], [10],
                           datetime.now(timezone.utc).timestamp())
        job = self.store.pending(clone.NEWS_SOURCE_ID, self.route["queue"])
        original = message(10, "西港新闻正文")
        original.reply_markup = object()
        reader = SimpleNamespace(get_messages=AsyncMock(return_value=[original]))
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(id=501)),
            send_file=AsyncMock(),
        )
        await clone.publish(reader, bot, self.source, self.target, self.store, self.route, job)
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args[1], "西港新闻正文")
        self.assertEqual(self.button_labels(bot.send_message.await_args.kwargs["buttons"]), [
            ["泽锐外送", "查车/查护照"],
            ["联系泽锐秒安排/查看更多"],
        ])
        self.assertEqual(
            self.button_urls(bot.send_message.await_args.kwargs["buttons"]),
            ["https://t.me/xizerui99", "https://t.me/zeruicc101", "https://t.me/xizerui"])
        bot.send_file.assert_not_awaited()
        row = self.store.connection.execute("SELECT status,result_ids FROM jobs").fetchone()
        self.assertEqual(row["status"], "sent")
        self.assertEqual(json.loads(row["result_ids"]), [501])
        self.assertEqual(self.store.cloned_id(clone.NEWS_SOURCE_ID, 10), 501)

    async def test_single_media_without_text_is_copied_without_buttons(self):
        self.store.enqueue(clone.NEWS_SOURCE_ID, self.route["queue"], [14],
                           datetime.now(timezone.utc).timestamp())
        job = self.store.pending(clone.NEWS_SOURCE_ID, self.route["queue"])
        photo = types.MessageMediaPhoto()
        item = message(14, "", media=photo)
        item.photo = object()
        reader = SimpleNamespace(
            get_messages=AsyncMock(return_value=[item]),
            download_media=AsyncMock(return_value="plain.jpg"),
        )
        bot = SimpleNamespace(
            send_file=AsyncMock(return_value=SimpleNamespace(id=612)),
            send_message=AsyncMock(),
        )
        await clone.publish(reader, bot, self.source, self.target, self.store, self.route, job)
        self.assertIsNone(bot.send_file.await_args.kwargs.get("buttons"))
        bot.send_message.assert_not_awaited()

    async def test_single_media_is_copied_with_destination_buttons(self):
        self.store.enqueue(clone.NEWS_SOURCE_ID, self.route["queue"], [13],
                           datetime.now(timezone.utc).timestamp())
        job = self.store.pending(clone.NEWS_SOURCE_ID, self.route["queue"])
        photo = types.MessageMediaPhoto()
        item = message(13, "单图说明", media=photo)
        item.photo = object()
        item.reply_markup = object()
        reader = SimpleNamespace(
            get_messages=AsyncMock(return_value=[item]),
            download_media=AsyncMock(return_value="one.jpg"),
        )
        bot = SimpleNamespace(
            send_file=AsyncMock(return_value=SimpleNamespace(id=611)),
            send_message=AsyncMock(),
        )
        await clone.publish(reader, bot, self.source, self.target, self.store, self.route, job)
        self.assertEqual(bot.send_file.await_args.args[1], "one.jpg")
        self.assertEqual(self.button_labels(bot.send_file.await_args.kwargs["buttons"]), [
            ["泽锐外送", "查车/查护照"],
            ["联系泽锐秒安排/查看更多"],
        ])
        bot.send_message.assert_not_awaited()
        self.assertEqual(self.store.cloned_id(clone.NEWS_SOURCE_ID, 13), 611)

    async def test_album_media_are_copied_without_buttons_or_companion(self):
        self.store.enqueue(clone.NEWS_SOURCE_ID, self.route["queue"], [11, 12],
                           datetime.now(timezone.utc).timestamp())
        job = self.store.pending(clone.NEWS_SOURCE_ID, self.route["queue"])
        photo = types.MessageMediaPhoto()
        first = message(11, "", media=photo, grouped_id=99)
        second = message(12, "", media=photo, grouped_id=99)
        first.photo = object()
        second.photo = object()
        first.reply_markup = object()
        reader = SimpleNamespace(
            get_messages=AsyncMock(side_effect=[[first, second], [first, second]]),
            download_media=AsyncMock(side_effect=["one.jpg", "two.jpg"]),
        )
        bot = SimpleNamespace(
            send_file=AsyncMock(return_value=[SimpleNamespace(id=601), SimpleNamespace(id=602)]),
            send_message=AsyncMock(),
        )
        await clone.publish(reader, bot, self.source, self.target, self.store, self.route, job)
        self.assertEqual(bot.send_file.await_args.args[1], ["one.jpg", "two.jpg"])
        self.assertNotIn("buttons", bot.send_file.await_args.kwargs)
        bot.send_message.assert_not_awaited()
        self.assertEqual(self.store.cloned_id(clone.NEWS_SOURCE_ID, 12), 602)
        row = self.store.connection.execute("SELECT result_ids FROM jobs").fetchone()
        self.assertEqual(json.loads(row["result_ids"]), [601, 602])

    async def test_reply_uses_cloned_parent_when_available(self):
        self.store.remember(clone.NEWS_SOURCE_ID, [20], [700])
        self.store.enqueue(clone.NEWS_SOURCE_ID, self.route["queue"], [21],
                           datetime.now(timezone.utc).timestamp())
        job = self.store.pending(clone.NEWS_SOURCE_ID, self.route["queue"])
        reply = SimpleNamespace(reply_to_msg_id=20, reply_to_peer_id=None)
        reader = SimpleNamespace(
            get_messages=AsyncMock(return_value=[message(21, "跟帖", reply_to=reply)]))
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=701)))
        await clone.publish(reader, bot, self.source, self.target, self.store, self.route, job)
        self.assertEqual(bot.send_message.await_args.kwargs["reply_to"], 700)
        self.assertEqual(self.button_labels(bot.send_message.await_args.kwargs["buttons"])[0][0], "泽锐外送")

    async def test_check_route_uses_its_own_three_buttons(self):
        route = clone.ROUTES[1]
        self.store.enqueue(clone.CHECK_SOURCE_ID, route["queue"], [30],
                           datetime.now(timezone.utc).timestamp())
        job = self.store.pending(clone.CHECK_SOURCE_ID, route["queue"])
        reader = SimpleNamespace(get_messages=AsyncMock(return_value=[message(30, "西港查车")]))
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=801)))
        await clone.publish(
            reader, bot, SimpleNamespace(id=clone.CHECK_SOURCE_ID),
            SimpleNamespace(id=clone.CHECK_TARGET_ID), self.store, route, job)
        self.assertEqual(self.button_labels(bot.send_message.await_args.kwargs["buttons"]), [
            ["泽锐外送", "东南亚大事件"],
            ["联系泽锐秒安排/查看更多"],
        ])
        self.assertEqual(
            self.button_urls(bot.send_message.await_args.kwargs["buttons"]),
            ["https://t.me/xizerui99", "https://t.me/zeruidny101", "https://t.me/xizerui"])

    async def test_scan_enqueues_new_text_after_live_cursor(self):
        self.store.initialize_live(clone.NEWS_SOURCE_ID, 30)
        fresh = message(31, "新帖")

        async def iterator(*_args, **_kwargs):
            yield fresh

        reader = SimpleNamespace(iter_messages=iterator)
        await clone.scan(reader, self.source, self.store, self.route)
        job = self.store.pending(clone.NEWS_SOURCE_ID, self.route["queue"])
        self.assertEqual(json.loads(job["message_ids"]), [31])
        self.assertEqual(self.store.cursor(clone.NEWS_SOURCE_ID)["live"], 31)
        await clone.scan(reader, self.source, self.store, self.route)
        queued = self.store.connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
        self.assertEqual(queued, 1)
