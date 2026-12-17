import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import requests
from telebot import apihelper
from telethon import types

import giveaway_alerts as alerts


def giveaway(message_id, *, months=3, stars=None, until=None):
    media = types.MessageMediaGiveaway(
        channels=[alerts.SOURCE_ID], quantity=3,
        until_date=until or datetime.now(timezone.utc) + timedelta(days=1),
        months=months, stars=stars)
    return SimpleNamespace(id=message_id, media=media)


class GiveawayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = alerts.GiveawayAlerts(":memory:", 100)
        self.addCleanup(self.store.close)

    def test_only_new_premium_giveaways_from_source_are_queued_once(self):
        messages = [
            giveaway(100), giveaway(101), giveaway(102, months=None, stars=500),
            SimpleNamespace(id=103, media=None, action=types.MessageActionGiveawayLaunch()),
            SimpleNamespace(id=104, media=types.MessageMediaGiveawayResults(
                channel_id=alerts.SOURCE_ID, launch_msg_id=101, winners_count=1,
                unclaimed_count=0, winners=[], until_date=None)),
        ]
        self.store.enqueue(123, messages)
        self.store.enqueue(alerts.SOURCE_ID, messages)
        self.store.enqueue(alerts.SOURCE_ID, messages)
        rows = self.store.connection.execute("SELECT message_id,status FROM alerts").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(101, "queued")])

    async def run_once(self, bot, recipient=(123, alerts.RECIPIENT)):
        with patch.object(alerts.telebot, "TeleBot", return_value=bot), \
                patch.object(alerts, "resolve_recipient", return_value=recipient), \
                patch.object(alerts.asyncio, "sleep", new_callable=AsyncMock,
                             side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await alerts.worker(self.store, "test-token")

    async def test_notifies_registered_recipient_with_source_link(self):
        self.store.enqueue(alerts.SOURCE_ID, [giveaway(101)])
        bot = SimpleNamespace(
            get_chat=MagicMock(return_value=SimpleNamespace(type="private", username="x_q321")),
            send_message=MagicMock())
        await self.run_once(bot)
        args = bot.send_message.call_args
        self.assertEqual(args.args[0], 123)
        self.assertIn("https://t.me/svip/101", args.args[1])
        self.assertEqual(self.store.connection.execute("SELECT status FROM alerts").fetchone()[0], "sent")

    async def test_unreachable_or_wrong_recipient_is_not_sent(self):
        self.store.enqueue(alerts.SOURCE_ID, [giveaway(101)])
        bot = SimpleNamespace(
            get_chat=MagicMock(return_value=SimpleNamespace(type="private", username="other")),
            send_message=MagicMock())
        await self.run_once(bot)
        bot.send_message.assert_not_called()
        self.assertEqual(self.store.connection.execute("SELECT status FROM alerts").fetchone()[0], "queued")

    async def test_recipient_who_has_not_started_bot_remains_queued(self):
        self.store.enqueue(alerts.SOURCE_ID, [giveaway(101)])
        bot = SimpleNamespace(get_chat=MagicMock(), send_message=MagicMock())
        with patch.object(alerts.telebot, "TeleBot", return_value=bot), \
                patch.object(alerts, "resolve_recipient", side_effect=ValueError("not registered")), \
                patch.object(alerts.asyncio, "sleep", new_callable=AsyncMock,
                             side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await alerts.worker(self.store, "test-token")
        bot.get_chat.assert_not_called()
        bot.send_message.assert_not_called()
        self.assertEqual(self.store.connection.execute("SELECT status FROM alerts").fetchone()[0], "queued")

    async def test_timeout_is_not_retried(self):
        self.store.enqueue(alerts.SOURCE_ID, [giveaway(101)])
        bot = SimpleNamespace(
            get_chat=MagicMock(return_value=SimpleNamespace(type="private", username="x_q321")),
            send_message=MagicMock(side_effect=requests.Timeout()))
        await self.run_once(bot)
        self.assertEqual(self.store.connection.execute(
            "SELECT status FROM alerts WHERE message_id=101").fetchone()[0], "uncertain")

    def test_interrupted_send_stays_uncertain_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alerts.sqlite3"
            store = alerts.GiveawayAlerts(path, 100)
            store.enqueue(alerts.SOURCE_ID, [giveaway(101)])
            with store.connection:
                store.connection.execute("UPDATE alerts SET status='sending'")
            store.close()
            store = alerts.GiveawayAlerts(path, 200)
            try:
                self.assertEqual(store.connection.execute("SELECT status FROM alerts").fetchone()[0], "uncertain")
                self.assertEqual(store.connection.execute(
                    "SELECT value FROM settings WHERE key='boundary'").fetchone()[0], 100)
            finally:
                store.close()

    async def test_flood_wait_keeps_queue_and_persists_deadline(self):
        self.store.enqueue(alerts.SOURCE_ID, [giveaway(101)])
        response = SimpleNamespace()
        error = apihelper.ApiTelegramException(
            "sendMessage", response,
            {"error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 120}})
        bot = SimpleNamespace(
            get_chat=MagicMock(return_value=SimpleNamespace(type="private", username="x_q321")),
            send_message=MagicMock(side_effect=error))
        before = datetime.now(timezone.utc).timestamp()
        await self.run_once(bot)
        self.assertEqual(self.store.connection.execute("SELECT status FROM alerts").fetchone()[0], "queued")
        self.assertGreaterEqual(self.store.connection.execute(
            "SELECT value FROM settings WHERE key='not_before'").fetchone()[0], before + 120)

    async def test_expired_giveaway_is_not_notified(self):
        self.store.enqueue(alerts.SOURCE_ID, [
            giveaway(101, until=datetime.now(timezone.utc) - timedelta(seconds=1))])
        bot = SimpleNamespace(get_chat=MagicMock(), send_message=MagicMock())
        await self.run_once(bot)
        bot.send_message.assert_not_called()
        self.assertEqual(self.store.connection.execute("SELECT status FROM alerts").fetchone()[0], "expired")
