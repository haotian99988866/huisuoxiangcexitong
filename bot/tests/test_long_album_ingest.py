import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import errors, types

import long_album_ingest as ingest


def video(ident, duration, *, group=55, document_id=None, caption=""):
    document = SimpleNamespace(
        id=document_id or ident,
        attributes=[types.DocumentAttributeVideo(duration=duration, w=1920, h=1080)])
    return SimpleNamespace(
        id=ident, grouped_id=group, document=document,
        media=types.MessageMediaDocument(document=document), message=caption,
        entities=[types.MessageEntityBold(0, 1)] if caption else [],
        date=datetime.now(timezone.utc) - timedelta(minutes=2), noforwards=False)


class AlbumTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "albums.sqlite3"
        self.store = ingest.AlbumStore(self.path)
        self.addCleanup(self.store.close)
        self.store.initialize(10)
        self.store.set_enabled(True)
        self.source = SimpleNamespace(id=ingest.SOURCE_ID, noforwards=False)
        self.target = SimpleNamespace(id=ingest.TARGET_ID)
        self.messages = [video(11, 1200, caption="原文"), video(12, 1201)]
        self.client = SimpleNamespace(
            get_entity=AsyncMock(return_value=self.source),
            get_messages=AsyncMock(return_value=self.messages),
            forward_messages=AsyncMock(return_value=[SimpleNamespace(id=101), SimpleNamespace(id=102)]))

        async def request(operation):
            return await operation()

        self.store.request = request
        self.album_patch = patch.object(ingest, "complete_album", AsyncMock(return_value=self.messages))
        self.album_patch.start()
        self.addCleanup(self.album_patch.stop)

    def enqueue(self):
        with self.store.connection:
            self.store.connection.execute(
                "INSERT INTO album_jobs(group_id,message_ids,historical) VALUES(55,?,1)",
                (json.dumps([11, 12]),))
        return self.store.pending_album()

    def row(self):
        return self.store.connection.execute("SELECT * FROM album_jobs").fetchone()

    def use_live_source(self, config=ingest.KOREAN_LIVE_SOURCE):
        self.store.config = replace(config, live_only=True)
        self.source.id = self.store.config.source_id
        with self.store.connection:
            self.store.connection.execute("DELETE FROM album_progress")
        activation = int(self.messages[0].date.timestamp()) - 1
        with patch.object(ingest.time, "time", return_value=activation):
            self.store.initialize(10)
        return activation

    async def test_live_only_initialization_and_restart_preserve_cutoff(self):
        activation = self.use_live_source()
        self.assertEqual(self.store.activation(), activation)
        state = self.store.progress_row()
        self.assertEqual((state["boundary"], state["history"], state["live"], state["complete"]),
                         (10, 10, 10, 1))
        restarted = ingest.AlbumStore(self.path, config=self.store.config, recover=True)
        try:
            with patch.object(ingest.time, "time", return_value=activation + 100):
                restarted.initialize(99)
            self.assertEqual(restarted.activation(), activation)
            self.assertEqual(restarted.progress_row()["boundary"], 10)
        finally:
            restarted.close()
        self.client.iter_messages = AsyncMock()
        await ingest.scan_source(self.client, self.source, self.store, historical=True)
        self.client.iter_messages.assert_not_called()

    async def test_today_sources_collect_history_and_preserve_jobs_on_restart(self):
        for config in (ingest.KOREAN_LIVE_SOURCE, ingest.HUSRFH_SOURCE, ingest.XIUWU_SOURCE,
                       ingest.YHF_SOURCE, ingest.OOPLKMM_SOURCE, ingest.TBHEJIE_SOURCE,
                       ingest.MMK_SOURCE, ingest.JGFHD_SOURCE, ingest.GFHFYY_SOURCE,
                       ingest.MVSFHB_SOURCE, ingest.YCC_SOURCE, ingest.ZHLOQ_SOURCE,
                       ingest.LSPFULIKU_SOURCE):
            with self.subTest(source=config.source_username):
                path = self.path.with_name(f"{config.source_id}.sqlite3")
                store = ingest.AlbumStore(path, config=config)
                try:
                    store.initialize(10)
                    store.set_enabled(True)
                    store.request = self.store.request
                    with store.connection:
                        store.connection.execute(
                            "INSERT INTO service_settings VALUES('activation_at',?)"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (datetime.now(timezone.utc).timestamp(),))
                    messages = [video(1, 1201 if config.min_duration else 1), video(2, 1)]
                    source = SimpleNamespace(id=config.source_id, noforwards=False)

                    async def iterate(channel, **options):
                        self.assertEqual(options["min_id"], 0)
                        self.assertEqual(options["max_id"], 11)
                        for message in messages:
                            yield message

                    self.client.iter_messages = iterate
                    self.client.forward_messages.reset_mock()
                    with patch.object(ingest, "complete_album", AsyncMock(return_value=messages)):
                        await ingest.scan_source(self.client, source, store, historical=True)
                        job = store.pending_album()
                        self.assertIsNotNone(job)
                        self.assertEqual(job["historical"], 1)
                        await ingest.publish_album(self.client, source, self.target, store, job)
                    self.assertEqual(self.client.forward_messages.await_args.args[1], [1, 2])
                    messages = [
                        video(3, 1201 if config.min_duration else 1, group=56,
                              caption="https://example.test"),
                        video(4, 1, group=56),
                    ]
                    with store.connection:
                        store.connection.execute(
                            "INSERT INTO album_jobs(group_id,message_ids,historical) VALUES(56,'[3,4]',1)")
                    with patch.object(ingest, "complete_album", AsyncMock(return_value=messages)):
                        await ingest.publish_album(
                            self.client, source, self.target, store, store.pending_album())
                    status = store.connection.execute(
                        "SELECT status FROM album_jobs WHERE group_id=56").fetchone()[0]
                    self.assertEqual(status, "skipped" if config.reject_caption_contacts else "sent")
                finally:
                    store.close()
                restarted = ingest.AlbumStore(path, config=config, recover=True)
                try:
                    restarted.initialize(99)
                    self.assertEqual(restarted.progress_row()["boundary"], 10)
                    self.assertIsNone(restarted.pending_album())
                    self.assertEqual(restarted.connection.execute(
                        "SELECT COUNT(*) FROM album_jobs").fetchone()[0], 2)
                finally:
                    restarted.close()

    async def test_live_only_scans_new_single_video_and_forwards_it(self):
        self.use_live_source()
        short, long = video(11, 1200, group=None), video(12, 1201, group=None)

        async def iterate(source, **options):
            self.assertEqual(options, {"min_id": 10, "reverse": True, "limit": 50})
            yield short
            yield long

        self.client.iter_messages = iterate
        await ingest.scan_source(self.client, self.source, self.store, historical=False)
        job = self.store.pending_album()
        self.assertEqual((job["group_id"], job["historical"]), (-12, 0))
        self.client.get_messages.return_value = [long]
        self.client.forward_messages.return_value = [SimpleNamespace(id=102)]
        await ingest.publish_album(self.client, self.source, self.target, self.store, job)
        self.client.forward_messages.assert_awaited_once_with(
            self.target, [12], from_peer=self.source, drop_author=True,
            drop_media_captions=False, silent=True)

    async def test_live_only_rejects_album_crossing_message_or_time_boundary(self):
        activation = self.use_live_source()

        async def iterate(source, **options):
            yield self.messages[1]

        self.client.iter_messages = iterate
        for crosses_id in (True, False):
            with self.subTest(crosses_id=crosses_id):
                self.messages[0].id = 10 if crosses_id else 11
                self.messages[0].date = datetime.fromtimestamp(
                    activation + 1 if crosses_id else activation - 1, timezone.utc)
                await ingest.scan_source(self.client, self.source, self.store, historical=False)
                self.assertIsNone(self.store.pending_album())

    async def test_live_only_publish_rechecks_cutoff_and_preserves_complete_album(self):
        activation = self.use_live_source()
        self.enqueue()
        with self.store.connection:
            self.store.connection.execute("UPDATE album_jobs SET historical=0")
        self.messages[0].date = datetime.fromtimestamp(activation - 1, timezone.utc)
        with self.assertRaisesRegex(ValueError, "activation"):
            await ingest.publish_album(
                self.client, self.source, self.target, self.store, self.store.pending_album())
        self.client.forward_messages.assert_not_awaited()
        self.messages[0].date = self.messages[1].date
        await ingest.publish_album(
            self.client, self.source, self.target, self.store, self.store.pending_album())
        self.assertEqual(self.client.forward_messages.await_args.args[1], [11, 12])

    async def test_contact_filter_recognizes_plain_and_hidden_caption_links(self):
        self.use_live_source(ingest.HUSRFH_SOURCE)
        for caption, entities in (
            ("https://example.test/path", []),
            ("www.example.test", []),
            ("example.test/path", []),
            ("网址example.test/path", []),
            ("t.me/contact_name", []),
            ("tg://user?id=42", []),
            ("联系 @contact_name", []),
            ("联系＠contact_name", []),
            ("https://exam\u200bple.test", []),
            ("点这里", [types.MessageEntityTextUrl(0, 3, "https://example.test")]),
            ("某人", [types.MessageEntityMentionName(0, 2, 42)]),
            ("网站", [types.MessageEntityUrl(0, 2)]),
            ("账号", [types.MessageEntityMention(0, 2)]),
        ):
            with self.subTest(caption=caption, entities=entities):
                self.client.forward_messages.reset_mock()
                with self.store.connection:
                    self.store.connection.execute("DELETE FROM album_jobs")
                self.messages[1].message = caption
                self.messages[1].entities = entities
                self.enqueue()
                with self.store.connection:
                    self.store.connection.execute("UPDATE album_jobs SET historical=0")
                await ingest.publish_album(
                    self.client, self.source, self.target, self.store, self.store.pending_album())
                self.assertEqual(self.row()["status"], "skipped")
                self.client.forward_messages.assert_not_awaited()

    async def test_scan_skips_whole_album_when_only_one_member_has_contact(self):
        self.use_live_source(ingest.XIUWU_SOURCE)
        self.messages[1].message = "联系 @contact_name"

        async def iterate(source, **options):
            for message in self.messages:
                yield message

        self.client.iter_messages = iterate
        await ingest.scan_source(self.client, self.source, self.store, historical=False)
        self.assertIsNone(self.store.pending_album())
        self.assertEqual(self.row()["status"], "skipped")
        self.assertEqual(json.loads(self.row()["message_ids"]), [11, 12])
        self.assertIn("contact", self.row()["error"])
        self.assertEqual(self.store.progress_row()["live"], 12)

    async def test_new_source_forwards_clean_single_photos_and_short_videos(self):
        self.use_live_source(ingest.HUSRFH_SOURCE)
        photo = SimpleNamespace(
            id=11, grouped_id=None, document=None,
            media=types.MessageMediaPhoto(photo=SimpleNamespace(id=11)),
            message="照片说明，视频文件clip.mp4，1920×1080", entities=[], date=self.messages[0].date)
        short = video(12, 1, group=None, caption="短片")
        text = SimpleNamespace(
            id=13, grouped_id=None, document=None, media=None,
            message="纯文字", entities=[], date=photo.date)

        async def iterate(source, **options):
            for message in (photo, short, text):
                yield message

        self.client.iter_messages = iterate
        await ingest.scan_source(self.client, self.source, self.store, historical=False)
        jobs = self.store.connection.execute("SELECT * FROM album_jobs ORDER BY rowid").fetchall()
        self.assertEqual({job["group_id"] for job in jobs}, {-11, -12})
        for job in jobs:
            message = {-11: photo, -12: short}[job["group_id"]]
            self.client.get_messages.return_value = [message]
            self.client.forward_messages.return_value = [SimpleNamespace(id=message.id + 100)]
            await ingest.publish_album(self.client, self.source, self.target, self.store, job)
        self.assertEqual(self.client.forward_messages.await_count, 2)

    async def test_publish_rechecks_link_added_to_queued_single_media(self):
        self.use_live_source(ingest.XIUWU_SOURCE)
        single = video(11, 1, group=None)

        async def iterate(source, **options):
            yield single

        self.client.iter_messages = iterate
        await ingest.scan_source(self.client, self.source, self.store, historical=False)
        job = self.store.pending_album()
        self.assertEqual(job["status"], "queued")
        single.message = "https://example.test"
        self.client.get_messages.return_value = [single]
        await ingest.publish_album(self.client, self.source, self.target, self.store, job)
        self.assertEqual(self.row()["status"], "skipped")
        self.client.forward_messages.assert_not_awaited()

    async def test_contact_filter_does_not_change_existing_sources(self):
        self.messages[0].message = "https://example.test @contact_name"
        await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
        self.assertEqual(self.row()["status"], "sent")

    async def test_forwards_whole_album_without_author_or_removing_captions(self):
        photo = SimpleNamespace(
            id=13, grouped_id=55, document=None,
            media=types.MessageMediaPhoto(photo=SimpleNamespace(id=13)),
            message="照片说明", entities=[], date=self.messages[0].date, noforwards=False)
        self.messages.append(photo)
        self.client.forward_messages.return_value.append(SimpleNamespace(id=103))
        with self.store.connection:
            self.store.connection.execute(
                "INSERT INTO album_jobs(group_id,message_ids,historical) VALUES(55,?,1)",
                (json.dumps([11, 12, 13]),))
        await ingest.publish_album(self.client, self.source, self.target, self.store, self.store.pending_album())
        args, kwargs = self.client.forward_messages.await_args
        self.assertEqual(args, (self.target, [11, 12, 13]))
        self.assertIs(kwargs["from_peer"], self.source)
        self.assertTrue(kwargs["drop_author"])
        self.assertFalse(kwargs["drop_media_captions"])
        self.client.get_entity.assert_not_awaited()
        self.assertEqual(self.row()["status"], "sent")
        self.assertEqual(json.loads(self.row()["result_ids"]), [101, 102, 103])
        self.assertEqual(self.store.connection.execute("SELECT COUNT(*) FROM album_owned").fetchone()[0], 2)

    async def test_exactly_twenty_minutes_is_not_eligible(self):
        self.messages[1].document.attributes[0].duration = 1200
        await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
        self.assertEqual(self.row()["status"], "skipped")
        self.client.forward_messages.assert_not_awaited()

    async def test_photo_source_forwards_photo_albums_and_short_videos(self):
        for config in (ingest.MMB520A_SOURCE, ingest.MMK_SOURCE, ingest.JGFHD_SOURCE,
                       ingest.GFHFYY_SOURCE, ingest.MVSFHB_SOURCE, ingest.YCC_SOURCE,
                       ingest.ZHLOQ_SOURCE, ingest.LSPFULIKU_SOURCE):
            self.store.config = config
            self.source.id = config.source_id
            for photos_only in (False, True):
                with self.subTest(source=config.source_username, photos_only=photos_only):
                    with self.store.connection:
                        self.store.connection.execute("DELETE FROM album_jobs")
                    self.messages = [video(11, 10, caption="原文"), video(12, 10)]
                    if photos_only:
                        for message in self.messages:
                            message.document = None
                            message.media = types.MessageMediaPhoto(photo=SimpleNamespace(id=message.id))
                    await ingest.publish_album(
                        self.client, self.source, self.target, self.store, self.enqueue())
                    self.assertEqual(self.row()["status"], "sent")

    async def test_photo_source_scans_and_forwards_single_media_but_not_text(self):
        photo = SimpleNamespace(
            id=1, grouped_id=None, document=None,
            media=types.MessageMediaPhoto(photo=SimpleNamespace(id=1)),
            message="", entities=[], date=self.messages[0].date)
        short = video(2, 5, group=None)
        text = SimpleNamespace(
            id=3, grouped_id=None, document=None, media=None,
            message="纯文字", entities=[], date=photo.date)

        async def iterate(source, **options):
            for item in (photo, short, text):
                yield item

        self.client.iter_messages = iterate
        for config in (ingest.MMB520A_SOURCE, ingest.MMK_SOURCE, ingest.JGFHD_SOURCE,
                       ingest.GFHFYY_SOURCE, ingest.MVSFHB_SOURCE, ingest.YCC_SOURCE,
                       ingest.ZHLOQ_SOURCE, ingest.LSPFULIKU_SOURCE):
            with self.subTest(source=config.source_username):
                self.store.config = config
                self.source.id = config.source_id
                with self.store.connection:
                    self.store.connection.execute("DELETE FROM album_jobs")
                    self.store.connection.execute("UPDATE album_progress SET history=0,complete=0")
                await ingest.scan_source(self.client, self.source, self.store, historical=True)
                jobs = self.store.connection.execute("SELECT * FROM album_jobs ORDER BY rowid").fetchall()
                self.assertEqual({row["group_id"] for row in jobs}, {-1, -2})
                for job in jobs:
                    ident = -job["group_id"]
                    self.client.get_messages.return_value = [photo if ident == 1 else short]
                    self.client.forward_messages.return_value = [SimpleNamespace(id=100 + ident)]
                    await ingest.publish_album(self.client, self.source, self.target, self.store, job)
                self.assertEqual(self.store.connection.execute(
                    "SELECT COUNT(*) FROM album_jobs WHERE status='sent'").fetchone()[0], 2)
                self.assertEqual(self.store.progress_row()["history"], 3)

    async def test_original_sources_still_ignore_single_media_and_short_albums(self):
        batch = [video(1, 2000, group=None), video(2, 5), video(3, 10)]

        async def iterate(source, **options):
            for item in batch:
                yield item

        self.client.iter_messages = iterate
        with patch.object(ingest, "complete_album", AsyncMock(return_value=batch[1:])):
            await ingest.scan_source(self.client, self.source, self.store, historical=True)
        self.assertIsNone(self.store.pending_album())

    async def test_long_single_video_sources_require_strictly_more_than_twenty_minutes(self):
        for config in (ingest.VIDEOS_HD_SOURCE, ingest.OOPLKMM_SOURCE, ingest.TBHEJIE_SOURCE):
            with self.subTest(source=config.source_username):
                self.store.config = config
                self.source.id = config.source_id
                with self.store.connection:
                    self.store.connection.execute("DELETE FROM album_jobs")
                    self.store.connection.execute("UPDATE album_progress SET history=0,complete=0")
                short = video(1, 1200, group=None)
                long = video(2, 1201, group=None)

                async def iterate(source, **options):
                    yield short
                    yield long

                self.client.iter_messages = iterate
                self.client.forward_messages.reset_mock()
                await ingest.scan_source(self.client, self.source, self.store, historical=True)
                job = self.store.pending_album()
                self.assertEqual(job["group_id"], -2)
                self.assertEqual(json.loads(job["message_ids"]), [2])
                self.assertEqual(self.store.connection.execute(
                    "SELECT COUNT(*) FROM album_jobs").fetchone()[0], 1)
                self.client.get_messages.return_value = [long]
                self.client.forward_messages.return_value = [SimpleNamespace(id=102)]
                await ingest.publish_album(self.client, self.source, self.target, self.store, job)
                self.client.forward_messages.assert_awaited_once_with(
                    self.target, [2], from_peer=self.source, drop_author=True,
                    drop_media_captions=False, silent=True)
                self.assertEqual(self.row()["status"], "sent")

    async def test_single_video_shortened_to_twenty_minutes_is_not_published(self):
        self.store.config = ingest.VIDEOS_HD_SOURCE
        self.source.id = self.store.config.source_id
        with self.store.connection:
            self.store.connection.execute(
                "INSERT INTO album_jobs(group_id,message_ids,historical) VALUES(-1,'[1]',1)")
        self.client.get_messages.return_value = [video(1, 1200, group=None)]
        await ingest.publish_album(
            self.client, self.source, self.target, self.store, self.store.pending_album())
        self.client.forward_messages.assert_not_awaited()
        self.assertEqual(self.row()["status"], "skipped")

    async def test_deleted_single_media_is_not_forwarded(self):
        self.store.config = ingest.MMB520A_SOURCE
        self.source.id = self.store.config.source_id
        with self.store.connection:
            self.store.connection.execute(
                "INSERT INTO album_jobs(group_id,message_ids,historical) VALUES(-1,'[1]',1)")
        self.client.get_messages.return_value = [None]
        with self.assertRaisesRegex(ValueError, "unavailable"):
            await ingest.publish_album(
                self.client, self.source, self.target, self.store, self.store.pending_album())
        self.client.forward_messages.assert_not_awaited()

    async def test_any_existing_video_skips_entire_album(self):
        self.store.config = replace(ingest.ORIGINAL_SOURCE, deduplicate=True)
        with self.store.connection:
            self.store.connection.execute("INSERT INTO album_owned VALUES(12,99)")
        await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
        self.assertEqual(self.row()["status"], "duplicate")
        self.client.forward_messages.assert_not_awaited()

    async def test_non_deduplicating_sources_publish_without_inventory_or_dedup(self):
        for config in ingest.SOURCES:
            with self.subTest(source=config.source_username):
                with self.store.connection:
                    self.store.connection.execute("DELETE FROM album_jobs")
                    self.store.connection.execute("INSERT OR IGNORE INTO album_owned VALUES(12,99)")
                self.store.config = config
                self.source.id = config.source_id
                self.client.forward_messages.reset_mock()
                self.assertTrue(await ingest.scan_target(self.client, self.target, self.store))
                job = self.enqueue()
                if config.live_only:
                    with self.store.connection:
                        self.store.connection.execute(
                            "INSERT INTO service_settings VALUES('activation_at',?)"
                            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (int(self.messages[0].date.timestamp()) - 1,))
                        self.store.connection.execute("UPDATE album_jobs SET historical=0")
                    job = self.store.pending_album()
                await ingest.publish_album(self.client, self.source, self.target, self.store, job)
                self.assertEqual(self.row()["status"], "sent")
                self.client.forward_messages.assert_awaited_once()

    async def test_missing_album_member_never_sends_partial_album(self):
        self.album_patch.stop()
        self.client.get_messages.return_value = [self.messages[0], None]
        with self.assertRaisesRegex(ValueError, "unavailable"):
            await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
        self.client.forward_messages.assert_not_awaited()

    async def test_publication_checks_album_with_one_source_message_fetch(self):
        self.album_patch.stop()
        await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
        self.assertEqual(self.client.get_messages.await_count, 1)
        self.assertEqual(self.row()["status"], "sent")

    async def test_changed_album_never_sends(self):
        job = self.enqueue()
        with patch.object(ingest, "complete_album", AsyncMock(return_value=self.messages[:1])):
            with self.assertRaisesRegex(ValueError, "changed"):
                await ingest.publish_album(self.client, self.source, self.target, self.store, job)
        self.client.forward_messages.assert_not_awaited()

    async def test_telegram_rejects_protected_source_and_pauses(self):
        self.source.noforwards = True
        self.messages[0].noforwards = True
        self.client.forward_messages.side_effect = errors.ChatForwardsRestrictedError(request=None)
        with self.assertRaises(errors.ChatForwardsRestrictedError):
            await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
        self.assertEqual(self.row()["status"], "failed")
        self.assertFalse(self.store.enabled())
        self.client.forward_messages.assert_awaited_once()

    async def test_unavailable_duration_requires_review(self):
        self.messages[1].document.attributes[0].duration = None
        with self.assertRaisesRegex(ValueError, "duration unavailable"):
            await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
        self.client.forward_messages.assert_not_awaited()

    async def test_pause_before_send_does_not_publish(self):
        self.store.set_enabled(False)
        await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
        self.assertEqual(self.row()["status"], "queued")
        self.client.forward_messages.assert_not_awaited()

    async def test_flood_wait_keeps_job_queued(self):
        self.client.forward_messages.side_effect = errors.FloodWaitError(request=None, capture=60)
        with self.assertRaises(errors.FloodWaitError):
            await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
        self.assertEqual(self.row()["status"], "queued")

    async def test_rate_limit_deadline_survives_restart(self):
        async def limited():
            raise errors.FloodWaitError(request=None, capture=30)
        with patch.object(ingest.time, "time", return_value=1000):
            with self.assertRaises(errors.FloodWaitError):
                await ingest.AlbumStore.request(self.store, limited)
        restarted = ingest.AlbumStore(self.path)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.deadline(), 1031)

    async def test_sources_share_and_persist_rate_limit(self):
        limiter = ingest.SharedRateLimiter(self.path.parent / "rate.sqlite3", [1010])
        self.addCleanup(limiter.close)
        other = ingest.AlbumStore(self.path.parent / "other.sqlite3", limiter=limiter)
        self.addCleanup(other.close)
        self.store.limiter = limiter

        async def limited():
            raise errors.FloodWaitError(request=None, capture=30)

        with patch.object(ingest.time, "time", return_value=1010):
            with self.assertRaises(errors.FloodWaitError):
                await ingest.AlbumStore.request(self.store, limited)
            self.assertEqual(limiter.deadline(), 1041)
            other.postpone(200)
        restarted = ingest.SharedRateLimiter(self.path.parent / "rate.sqlite3")
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.deadline(), 1210)

    async def test_turn_waits_ten_seconds_but_requests_do_not_add_delays(self):
        limiter = ingest.SharedRateLimiter(self.path.parent / "rate.sqlite3")
        self.addCleanup(limiter.close)
        operation = AsyncMock(return_value="ok")

        async def turn():
            self.assertEqual(await limiter.request(operation), "ok")
            self.assertEqual(await limiter.request(operation), "ok")

        with patch.object(ingest.time, "time", return_value=1000):
            await limiter.run_turn(turn)
            self.assertEqual(limiter.deadline(), 1010)
        with patch.object(ingest.time, "time", return_value=1010):
            await limiter.run_turn(turn)
            self.assertEqual(limiter.deadline(), 1020)
        self.assertEqual(operation.await_count, 4)

    async def test_flood_wait_during_turn_is_not_shortened_by_turn_pacing(self):
        limiter = ingest.SharedRateLimiter(self.path.parent / "rate.sqlite3")
        self.addCleanup(limiter.close)
        operation = AsyncMock(side_effect=errors.FloodWaitError(request=None, capture=30))

        async def turn():
            await limiter.request(operation)

        with patch.object(ingest.time, "time", return_value=1000):
            with self.assertRaises(errors.FloodWaitError):
                await limiter.run_turn(turn)
            self.assertEqual(limiter.deadline(), 1031)

    async def test_queued_job_is_published_before_more_scanning(self):
        self.enqueue()
        source = types.Channel(
            id=ingest.SOURCE_ID, title="source", photo=types.ChatPhotoEmpty(),
            date=datetime.now(timezone.utc), broadcast=True, username=ingest.SOURCE_USERNAME)
        target = types.Channel(
            id=ingest.TARGET_ID, title="target", photo=types.ChatPhotoEmpty(),
            date=datetime.now(timezone.utc), broadcast=True, username=ingest.TARGET_USERNAME)
        client = SimpleNamespace(
            is_connected=lambda: True, disconnect=AsyncMock(),
            get_me=AsyncMock(return_value=SimpleNamespace(bot=False)),
            get_entity=AsyncMock(side_effect=[source, target]),
            get_permissions=AsyncMock(return_value=SimpleNamespace(is_admin=True, post_messages=True)))

        async def run_turn(operation):
            await operation()

        with patch.object(ingest, "AlbumStore", return_value=self.store), \
                patch.object(ingest, "create_reader", return_value=client), \
                patch.object(ingest, "scan_source", AsyncMock()) as scan, \
                patch.object(ingest, "publish_album", AsyncMock()) as publish, \
                patch.object(ingest.asyncio, "sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await ingest.source_worker(self.path.parent, ingest.ORIGINAL_SOURCE,
                                           SimpleNamespace(run_turn=run_turn))
        scan.assert_not_awaited()
        publish.assert_awaited_once()

    async def test_source_configuration_prevents_cross_channel_publication(self):
        config = ingest.AlbumSource(9, "other", 8, "target", "other.sqlite3")
        self.store.config = config
        job = self.enqueue()
        with self.assertRaises(ingest.SourceValidationError):
            await ingest.publish_album(self.client, self.source, self.target, self.store, job)
        self.client.forward_messages.assert_not_awaited()

    async def test_source_progress_and_switches_are_independent(self):
        other = ingest.AlbumStore(self.path.parent / ingest.AV688_SOURCE.state_file,
                                  config=ingest.AV688_SOURCE)
        self.addCleanup(other.close)
        self.assertFalse(other.enabled())
        other.initialize(100)
        other.set_enabled(True)
        other.set_enabled(False)
        self.assertTrue(self.store.enabled())
        self.assertEqual(self.store.progress_row()["boundary"], 10)
        self.assertEqual(other.progress_row()["boundary"], 100)

    async def test_uncertain_publication_disables_on_recovery(self):
        job = self.enqueue()
        self.store.update_album(job, "sending")
        restarted = ingest.AlbumStore(self.path, recover=True)
        self.addCleanup(restarted.close)
        self.assertFalse(restarted.enabled())
        self.assertEqual(restarted.connection.execute(
            "SELECT status FROM album_jobs").fetchone()[0], "uncertain")

    async def test_history_and_live_share_album_at_boundary(self):
        self.messages[0].id = 10
        self.messages[1].id = 11
        async def iterate(source, **options):
            yield self.messages[0] if options.get("max_id") else self.messages[1]
        self.client.iter_messages = iterate
        await ingest.scan_source(self.client, self.source, self.store, historical=True)
        await ingest.scan_source(self.client, self.source, self.store, historical=False)
        rows = self.store.connection.execute("SELECT * FROM album_jobs").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["message_ids"]), [10, 11])
        self.assertEqual(self.store.progress_row()["history"], 10)
        self.assertEqual(self.store.progress_row()["live"], 11)

    async def test_batch_queues_multiple_candidates_without_extra_interior_reads(self):
        with self.store.connection:
            self.store.connection.execute("UPDATE album_progress SET boundary=60 WHERE id=1")
        batch = [video(i, 60, group=100 + (i - 1) // 2) for i in range(1, 51)]
        batch[14].document.attributes[0].duration = 1201
        batch[30].document.attributes[0].duration = 1201

        async def iterate(source, **options):
            for item in batch:
                yield item

        async def resolve(client, source, group):
            return [item for item in batch if item.grouped_id == group[0].grouped_id]

        self.client.iter_messages = iterate
        with patch.object(ingest, "complete_album", AsyncMock(side_effect=resolve)) as resolve_album:
            await ingest.scan_source(self.client, self.source, self.store, historical=True)
        self.assertEqual(resolve_album.await_count, 9)
        rows = self.store.connection.execute(
            "SELECT message_ids FROM album_jobs ORDER BY rowid").fetchall()
        self.assertEqual([json.loads(row[0]) for row in rows], [[15, 16], [31, 32]])
        self.assertEqual(self.store.progress_row()["history"], 48)

    async def test_boundary_album_finds_long_video_outside_batch(self):
        with self.store.connection:
            self.store.connection.execute("UPDATE album_progress SET boundary=10 WHERE id=1")
        short = video(10, 30)
        long = video(11, 1201)

        async def iterate(source, **options):
            yield short

        self.client.iter_messages = iterate
        with patch.object(ingest, "complete_album", AsyncMock(return_value=[short, long])):
            await ingest.scan_source(self.client, self.source, self.store, historical=True)
        self.assertEqual(json.loads(self.store.pending_album()["message_ids"]), [10, 11])

    async def test_target_inventory_indexes_all_video_documents(self):
        self.store.config = replace(ingest.ORIGINAL_SOURCE, deduplicate=True)
        async def iterate(target, **options):
            for item in self.messages:
                yield item
        self.client.iter_messages = iterate
        self.assertTrue(await ingest.scan_target(self.client, self.target, self.store))
        self.assertEqual(self.store.progress_row()["target_cursor"], 12)
        self.assertEqual(self.store.connection.execute("SELECT COUNT(*) FROM album_owned").fetchone()[0], 2)

    async def test_empty_target_inventory_blocks_publication(self):
        self.store.config = replace(ingest.ORIGINAL_SOURCE, deduplicate=True)
        async def iterate(target, **options):
            if False:
                yield None
        self.client.iter_messages = iterate
        with self.assertRaisesRegex(ValueError, "empty or inaccessible"):
            await ingest.scan_target(self.client, self.target, self.store)
        self.assertEqual(self.store.progress_row()["target_cursor"], 0)
        self.store.confirm_empty_target()
        self.assertTrue(await ingest.scan_target(self.client, self.target, self.store))
