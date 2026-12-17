"""Notify a designated bot user about new Telegram Premium giveaways."""
import asyncio
import logging
import sqlite3
import time

import pymysql
import requests
import telebot
from telebot import apihelper
from telethon import types

from premium_balance import resolve_recipient

logger = logging.getLogger(__name__)
SOURCE_ID = 1770576689
RECIPIENT = "x_q321"
INTERVAL = 5


class GiveawayAlerts:
    def __init__(self, path, latest_id):
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        with self.connection:
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value REAL NOT NULL)")
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS alerts (message_id INTEGER PRIMARY KEY, "
                "expires_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'queued', error TEXT)")
            self.connection.execute(
                "INSERT OR IGNORE INTO settings VALUES ('boundary', ?)", (latest_id,))
            self.connection.execute(
                "UPDATE alerts SET status='uncertain', error='Interrupted during send; inspect recipient chat' "
                "WHERE status='sending'")

    def enqueue(self, source_id, messages):
        if source_id != SOURCE_ID:
            return
        boundary = self.connection.execute(
            "SELECT value FROM settings WHERE key='boundary'").fetchone()[0]
        with self.connection:
            for message in messages:
                media = getattr(message, "media", None)
                if (message.id <= boundary or not isinstance(media, types.MessageMediaGiveaway)
                        or not media.months or media.stars or media.until_date is None):
                    continue
                self.connection.execute(
                    "INSERT OR IGNORE INTO alerts(message_id,expires_at) VALUES (?,?)",
                    (message.id, media.until_date.timestamp()))

    def close(self):
        self.connection.close()

    def postpone(self, seconds):
        with self.connection:
            self.connection.execute(
                "INSERT INTO settings VALUES('not_before',?) "
                "ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)",
                (time.time() + seconds,))


async def worker(alerts, token):
    bot = telebot.TeleBot(token)
    while True:
        delay = 30
        try:
            now = time.time()
            deadline = alerts.connection.execute(
                "SELECT value FROM settings WHERE key='not_before'").fetchone()
            if deadline and deadline[0] > now:
                await asyncio.sleep(min(30, deadline[0] - now))
                continue
            with alerts.connection:
                alerts.connection.execute(
                    "UPDATE alerts SET status='expired',error='Giveaway ended before notification' "
                    "WHERE status='queued' AND expires_at<=?", (now,))
            job = alerts.connection.execute(
                "SELECT * FROM alerts WHERE status='queued' ORDER BY message_id LIMIT 1").fetchone()
            if job:
                try:
                    recipient, _ = await asyncio.to_thread(resolve_recipient, RECIPIENT)
                    chat = await asyncio.to_thread(bot.get_chat, recipient)
                    if chat.type != "private" or (chat.username or "").casefold() != RECIPIENT:
                        raise ValueError("Recipient identity does not match the configured username")
                except apihelper.ApiTelegramException as error:
                    if error.error_code == 429:
                        retry = int(error.result_json.get("parameters", {}).get("retry_after", 30)) + 1
                        alerts.postpone(max(INTERVAL, retry))
                    logger.warning("Giveaway recipient lookup failed; Telegram %s", error.error_code)
                    delay = 60
                except (ValueError, pymysql.MySQLError, apihelper.ApiException,
                        requests.RequestException, OSError) as error:
                    logger.warning("Giveaway recipient unavailable; will retry: %s", error)
                    delay = 60
                else:
                    if job["expires_at"] <= time.time():
                        continue
                    with alerts.connection:
                        alerts.connection.execute(
                            "UPDATE alerts SET status='sending',error=NULL WHERE message_id=?",
                            (job["message_id"],))
                    try:
                        await asyncio.to_thread(
                            bot.send_message, recipient,
                            f"🎁 @svip 发布了 Telegram Premium 会员抽奖：\n"
                            f"https://t.me/svip/{job['message_id']}",
                            disable_web_page_preview=True)
                    except apihelper.ApiTelegramException as error:
                        if error.error_code == 429:
                            retry = int(error.result_json.get("parameters", {}).get("retry_after", 30)) + 1
                            with alerts.connection:
                                alerts.connection.execute(
                                    "UPDATE alerts SET status='queued',error='Telegram429' WHERE message_id=?",
                                    (job["message_id"],))
                                alerts.connection.execute(
                                    "INSERT INTO settings VALUES('not_before',?) "
                                    "ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)",
                                    (time.time() + max(INTERVAL, retry),))
                        else:
                            status = "failed" if error.error_code in (400, 403) else "uncertain"
                            with alerts.connection:
                                alerts.connection.execute(
                                    "UPDATE alerts SET status=?,error=? WHERE message_id=?",
                                    (status, f"Telegram{error.error_code}", job["message_id"]))
                            logger.error("Giveaway notification %s: Telegram %s", status, error.error_code)
                    except (apihelper.ApiException, requests.RequestException, OSError) as error:
                        with alerts.connection:
                            alerts.connection.execute(
                                "UPDATE alerts SET status='uncertain',error=? WHERE message_id=?",
                                (type(error).__name__, job["message_id"]))
                        logger.error("Giveaway notification outcome uncertain: %s", type(error).__name__)
                    else:
                        with alerts.connection:
                            alerts.connection.execute(
                                "UPDATE alerts SET status='sent' WHERE message_id=?", (job["message_id"],))
                        logger.info("Giveaway notification sent for source message %s", job["message_id"])
                    alerts.postpone(INTERVAL)
                    delay = INTERVAL
        except sqlite3.Error:
            logger.exception("Giveaway notification store failed")
        await asyncio.sleep(delay)
