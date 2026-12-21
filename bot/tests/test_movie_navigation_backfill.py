from copy import copy
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import AsyncMock, patch

import pymysql
from telethon import Button, errors, types

from db import get_conn
import movie_navigation_backfill as backfill
from movie_navigation import movie_buttons


def markup(rows):
    return types.ReplyInlineMarkup(rows=[types.KeyboardInlineButtonRow(buttons=row) for row in rows])


def video(ident, *, buttons=None, forward=False, album=False):
    return SimpleNamespace(
        id=ident, video=True, document=SimpleNamespace(id=ident + 100),
        message=f"第{ident}集", entities=[], fwd_from=object() if forward else None,
        grouped_id=1 if album else None, reply_markup=buttons,
    )


class BackfillTests(unittest.TestCase):
    def test_existing_media_cooldown_is_respected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "media.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
                db.execute("INSERT INTO settings VALUES('not_before','150')")
                db.commit()
            with patch.object(backfill, "SOURCES", [object()]), \
                    patch.object(backfill, "store_path", return_value=path), \
                    patch.object(backfill.time, "time", return_value=100):
                self.assertEqual(backfill._media_cooldown(), 51)

    def test_recognizes_known_buttons_but_not_custom_buttons(self):
        self.assertTrue(backfill._recognized(None))
        old = markup([[Button.url("🤖 进入机器人", backfill.BOT_URL),
                       Button.url("💬 联系昊天", backfill.CONTACT_URL)]])
        self.assertTrue(backfill._recognized(old))
        self.assertTrue(backfill._styles_match(markup(movie_buttons())))
        self.assertTrue(backfill._styles_match(markup(movie_buttons(include_check=True))))
        self.assertTrue(backfill._recognized(markup(movie_buttons(include_check=True))))
        self.assertTrue(backfill._recognized(markup([
            [Button.url(text, url) for text, url in row] for row in backfill.LEGACY_MOVIE_MARKUP
        ])))
        self.assertFalse(backfill._recognized(markup([[Button.url("购买", "https://t.me/other")]])))

    def test_update_verification_rejects_changed_caption_and_media(self):
        before = video(1)
        after = copy(before)
        after.reply_markup = markup(movie_buttons())
        self.assertTrue(backfill._unchanged_media(before, after))
        after.message = "changed"
        self.assertFalse(backfill._unchanged_media(before, after))
        after.message = before.message
        after.document = SimpleNamespace(id=999)
        self.assertFalse(backfill._unchanged_media(before, after))


class BackfillDatabaseTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = get_conn()
        cls.database = "test_movie_nav_" + uuid.uuid4().hex[:12]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(host=cls.root.host, port=cls.root.port, user=cls.root.user,
                                   password=cls.root.password, database=cls.database, charset="utf8mb4",
                                   cursorclass=pymysql.cursors.DictCursor)
        cls.connect = staticmethod(connect)
        patcher = patch.object(backfill, "get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        backfill.ensure_tables()
        conn = connect()
        try:
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE movie_videos(channel_id VARCHAR(30),message_id BIGINT,"
                            "PRIMARY KEY(channel_id,message_id))")
                cur.executemany("INSERT INTO movie_videos VALUES(%s,%s)",
                                [(backfill.MOVIE_CHANNEL_ID, ident) for ident in range(1, 6)])
            conn.commit()
        finally:
            conn.close()

    @classmethod
    def cleanup_database(cls):
        with cls.root.cursor() as cur:
            cur.execute(f"DROP DATABASE `{cls.database}`")
        cls.root.close()

    def setUp(self):
        cooldown = patch.object(backfill, "_media_cooldown", return_value=0)
        cooldown.start()
        self.addCleanup(cooldown.stop)
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM movie_navigation_jobs")
                cur.execute("UPDATE movie_navigation_policy SET next_request_at=NULL,next_scan_at=NULL")
            conn.commit()
        finally:
            conn.close()

    def status(self):
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT message_id,status FROM movie_navigation_jobs ORDER BY message_id")
                return {row["message_id"]: row["status"] for row in cur.fetchall()}
        finally:
            conn.close()

    def client(self, messages):
        me = SimpleNamespace(bot=True, id=1)
        client = SimpleNamespace(
            connect=AsyncMock(), disconnect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
            get_me=AsyncMock(return_value=me),
            get_permissions=AsyncMock(return_value=SimpleNamespace(is_admin=True, edit_messages=True)),
            get_messages=AsyncMock(return_value=messages), edit_message=AsyncMock(),
        )
        return client

    async def test_skips_unsafe_entries_and_edits_only_one_per_cycle(self):
        old = video(2)
        changed = copy(old)
        changed.reply_markup = markup(movie_buttons())
        messages = [video(5, forward=True), video(4, album=True),
                    video(3, buttons=markup([[Button.url("其他", "https://t.me/other")]])),
                    old, video(1)]
        client = self.client(messages)
        client.edit_message.return_value = changed
        with patch.object(backfill, "_client", return_value=client), \
                patch.object(backfill, "resolve_channel", new=AsyncMock(return_value=object())), \
                patch.dict(backfill.os.environ, {"TELEGRAM_BOT_TOKEN": "1:test"}):
            await backfill.run_once()
            self.assertEqual(self.status(), {1: "pending", 2: "done", 3: "skipped",
                                             4: "skipped", 5: "skipped"})
            await backfill.run_once()
        self.assertEqual(client.edit_message.await_count, 1)

    async def test_legacy_movie_buttons_are_left_unchanged(self):
        client = self.client([video(5, buttons=markup([
            [Button.url(text, url) for text, url in row] for row in backfill.LEGACY_MOVIE_MARKUP
        ]))])
        with patch.object(backfill, "_client", return_value=client), \
                patch.object(backfill, "resolve_channel", new=AsyncMock(return_value=object())), \
                patch.dict(backfill.os.environ, {"TELEGRAM_BOT_TOKEN": "1:test"}):
            await backfill.run_once()
        self.assertEqual(self.status()[5], "done")
        client.edit_message.assert_not_awaited()

    async def test_new_navigation_is_not_rewritten_by_historical_backfill(self):
        client = self.client([video(5, buttons=markup(movie_buttons(include_check=True)))])
        with patch.object(backfill, "_client", return_value=client), \
                patch.object(backfill, "resolve_channel", new=AsyncMock(return_value=object())), \
                patch.dict(backfill.os.environ, {"TELEGRAM_BOT_TOKEN": "1:test"}):
            await backfill.run_once()
        self.assertEqual(self.status()[5], "done")
        client.edit_message.assert_not_awaited()

    async def test_flood_wait_persists_without_losing_job(self):
        client = self.client([video(5)])
        client.edit_message.side_effect = errors.FloodWaitError(request=None, capture=120)
        with patch.object(backfill, "_client", return_value=client), \
                patch.object(backfill, "resolve_channel", new=AsyncMock(return_value=object())), \
                patch.dict(backfill.os.environ, {"TELEGRAM_BOT_TOKEN": "1:test"}):
            await backfill.run_once()
            await backfill.run_once()
        self.assertEqual(self.status()[5], "pending")
        self.assertEqual(client.edit_message.await_count, 1)
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT TIMESTAMPDIFF(SECOND,UTC_TIMESTAMP(),next_request_at) AS wait "
                            "FROM movie_navigation_policy WHERE id=1")
                self.assertGreaterEqual(cur.fetchone()["wait"], 119)
        finally:
            conn.close()

    async def test_interrupted_edit_is_not_retried(self):
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO movie_navigation_jobs(message_id,status) VALUES(5,'applying')")
            conn.commit()
        finally:
            conn.close()
        client = self.client([video(4, forward=True), video(3, forward=True),
                              video(2, forward=True), video(1, forward=True)])
        with patch.object(backfill, "_client", return_value=client), \
                patch.object(backfill, "resolve_channel", new=AsyncMock(return_value=object())), \
                patch.dict(backfill.os.environ, {"TELEGRAM_BOT_TOKEN": "1:test"}):
            await backfill.run_once()
        self.assertEqual(self.status()[5], "uncertain")
        client.edit_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
