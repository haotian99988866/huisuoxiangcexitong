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
                await ingest.publish_album(self.client, self.source, self.target, self.store, self.enqueue())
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
        self.assertEqual(restarted.deadline(), 1150)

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
            self.assertEqual(limiter.deadline(), 1160)
            other.postpone(200)
        restarted = ingest.SharedRateLimiter(self.path.parent / "rate.sqlite3")
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.deadline(), 1210)

    async def test_shared_rate_limit_sets_thirty_second_deadline(self):
        limiter = ingest.SharedRateLimiter(self.path.parent / "rate.sqlite3")
        self.addCleanup(limiter.close)
        operation = AsyncMock(return_value="ok")
        with patch.object(ingest.time, "time", return_value=1000):
            self.assertEqual(await limiter.request(operation), "ok")
            self.assertEqual(limiter.deadline(), 1030)
        with patch.object(ingest.time, "time", return_value=1030):
            self.assertEqual(await limiter.request(operation), "ok")
            self.assertEqual(limiter.deadline(), 1060)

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
