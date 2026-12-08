import copy
from datetime import datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from telethon import errors, types

import delivery_archive_buttons as buttons


def media(ident, **fields):
    return {
        "id": ident, "venue_id": 7, "channel_id": buttons.CHANNELS[7],
        "message_id": ident + 100, "media_group_id": "album",
        "media_type": "photo", "person_id": 42, "profile_id": 42,
        "deleted_at": None, "merged_into_id": None, "consent_status": "granted",
        "archive_only": True, "ingest_status": "ready", "caption": "", "age": None,
        **fields,
    }


class ArchiveButtonPlanTests(unittest.TestCase):
    def test_archive_albums_get_one_stable_identity_without_changing_media(self):
        rows = []
        for venue in (7, 8, 9):
            rows.extend([
                media(venue * 10 + 2, venue_id=venue, channel_id=buttons.CHANNELS[venue],
                      media_type="video"),
                media(venue * 10 + 1, venue_id=venue, channel_id=buttons.CHANNELS[venue]),
            ])
        before = copy.deepcopy(rows)
        plan, review = buttons.build_plan(rows)
        self.assertEqual(len(plan), 3)
        self.assertEqual(review, [])
        self.assertEqual([item["message_id"] for item in plan], [171, 181, 191])
        self.assertTrue(all(item["person_id"] == 42 for item in plan))
        self.assertEqual(rows, before)

    def test_ordinary_attendance_gets_no_buttons_even_with_an_owner(self):
        self.assertEqual(buttons.build_plan([
            media(1, archive_only=False), media(2, archive_only=False),
        ]), ([], []))

    def test_mixed_ownership_or_unfinished_album_is_reported_not_merged(self):
        for fields in (
            {"person_id": 43, "profile_id": 43},
            {"person_id": None, "profile_id": None},
            {"archive_only": False},
            {"ingest_status": "pending"},
            {"ingest_status": "conflict"},
        ):
            with self.subTest(fields=fields):
                plan, review = buttons.build_plan([media(1), media(2, **fields)])
                self.assertEqual(plan, [])
                self.assertEqual(len(review), 1)

    def test_hidden_and_non_public_profiles_never_receive_an_entry(self):
        for fields in (
            {"age": 17}, {"consent_status": "unknown"}, {"deleted_at": "deleted"},
            {"merged_into_id": 99}, {"profile_id": None},
        ):
            with self.subTest(fields=fields):
                plan, review = buttons.build_plan([media(1, **fields)])
                self.assertEqual(plan, [])
                self.assertEqual(len(review), 1)

    def test_historical_flags_propagate_from_ordinary_media_before_planning(self):
        plan, review = buttons.build_plan([
            media(1, file_unique_id="same"),
            media(2, archive_only=False, media_group_id="other", age=17, file_unique_id="same"),
        ])
        self.assertEqual(plan, [])
        self.assertEqual(len(review), 1)

    def test_standalone_video_and_unrelated_channels(self):
        plan, _ = buttons.build_plan([
            media(1, media_group_id=None, media_type="video"),
            media(2, channel_id="-100999"),
        ])
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["message_id"], 101)

    def test_public_media_checks_keep_the_existing_per_category_scope(self):
        plan, review = buttons.build_plan([
            media(1, file_unique_id="same"),
            media(2, venue_id=8, channel_id=buttons.CHANNELS[8],
                  age=17, file_unique_id="same"),
        ])
        self.assertEqual([item["venue_id"] for item in plan], [7])
        self.assertEqual([item["venue_id"] for item in review], [8])

    def test_footer_only_contains_archive_label_and_direct_archive_target(self):
        for venue in (7, 8, 9):
            self.assertEqual(buttons.archive_footer(venue, 42), (
                "人员档案 · 42｜查看档案",
                f"https://t.me/haotianzhaopian_bot?startapp=archive_{venue}_42",
            ))

    @patch.dict("os.environ", {}, clear=True)
    @patch.object(buttons, "ensure_tables")
    @patch.object(buttons.threading, "Thread")
    def test_worker_defaults_to_off_without_ddl_or_threads(self, thread, ensure):
        bot = Mock()
        buttons.start_worker(bot)
        ensure.assert_not_called()
        thread.assert_not_called()
        bot.assert_not_called()


class ArchiveCaptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.item = {"venue_id": 7, "channel_id": buttons.CHANNELS[7],
                     "message_id": 101, "person_id": 42}
        self.message = types.Message(
            id=101, peer_id=types.PeerChannel(2219602447), message="原文😀",
            media=types.MessageMediaPhoto(photo=types.Photo(
                id=11, access_hash=1, file_reference=b"x", date=datetime.now(), sizes=[], dc_id=2)),
            entities=[types.MessageEntityBold(0, 2)],
        )
        self.client = AsyncMock()
        self.client.get_input_entity.return_value = types.InputPeerChannel(2219602447, 1)
        self.client.get_messages.return_value = self.message

        async def edit(channel, ident, **fields):
            return types.Message(
                id=ident, peer_id=self.message.peer_id, message=fields["text"],
                media=self.message.media, entities=fields["formatting_entities"],
            )
        self.client.edit_message.side_effect = edit

    async def test_append_preserves_original_media_entities_and_utf16_offsets(self):
        self.assertEqual(await buttons.append_archive_link(self.client, self.item), ("done", None))
        arguments = self.client.edit_message.call_args.kwargs
        self.assertTrue(arguments["text"].startswith("原文😀\n\n"))
        self.assertEqual(arguments["formatting_entities"][0], self.message.entities[0])
        self.assertEqual(arguments["formatting_entities"][-1].offset, 6)
        self.client.send_message.assert_not_called()
        self.message.message = arguments["text"]
        self.message.entities = arguments["formatting_entities"]
        self.assertEqual(await buttons.append_archive_link(self.client, self.item), ("done", None))
        self.assertEqual(self.client.edit_message.call_count, 1)

    async def test_empty_caption_gets_only_the_archive_label(self):
        self.message.message = ""
        self.message.entities = []
        self.assertEqual(await buttons.append_archive_link(self.client, self.item), ("done", None))
        self.assertEqual(self.client.edit_message.call_args.kwargs["text"], "人员档案 · 42｜查看档案")

    async def test_long_caption_or_different_existing_footer_is_reviewed_without_reposting(self):
        for original, reason in (
            ("😀" * 510, "CaptionTooLong"),
            ("原文\n\n人员档案 · 42｜查看档案", "ExistingArchiveLinkDiffers"),
            ("原文\n\n人员档案 · 99｜查看档案", "ExistingArchiveLabelDiffers"),
        ):
            self.message.message = original
            self.assertEqual(await buttons.append_archive_link(self.client, self.item), ("review", reason))
        self.client.edit_message.assert_not_called()
        self.client.send_message.assert_not_called()

    async def test_edit_response_is_checked_instead_of_assuming_success(self):
        self.client.edit_message.side_effect = None
        self.client.edit_message.return_value = self.message
        self.assertEqual(await buttons.append_archive_link(self.client, self.item),
                         ("review", "CaptionNotConfirmed"))


class ArchiveButtonWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.cursor = self.connection.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.side_effect = [{"acquired": 1}, {"waiting": 0}]
        self.cursor.fetchall.return_value = []
        self.client = AsyncMock()
        self.item = {"venue_id": 7, "channel_id": buttons.CHANNELS[7],
                     "message_id": 101, "person_id": 42}
        self.conn_patch = patch.object(buttons, "get_conn", return_value=self.connection)
        self.plan_patch = patch.object(buttons, "read_plan", return_value=([self.item], []))
        self.edit_patch = patch.object(buttons, "append_archive_link", new_callable=AsyncMock,
                                      return_value=("done", None))
        self.conn_patch.start()
        self.plan_patch.start()
        self.edit = self.edit_patch.start()
        self.addCleanup(self.conn_patch.stop)
        self.addCleanup(self.plan_patch.stop)
        self.addCleanup(self.edit_patch.stop)

    def saved_states(self):
        return [call.args[1] for call in self.cursor.execute.call_args_list
                if "SET status=%s,error=%s" in call.args[0]]

    async def test_edit_is_reserved_before_request_and_completed_posts_are_skipped(self):
        async def edit(*args):
            self.assertGreaterEqual(self.connection.commit.call_count, 1)
            return "done", None
        self.edit.side_effect = edit
        self.assertTrue(await buttons.process_once(self.client))
        self.edit.assert_called_once()
        self.assertEqual(self.saved_states(), [("done", None, buttons.CHANNELS[7], 101)])
        self.cursor.fetchone.side_effect = [{"acquired": 1}, {"waiting": 0}]
        self.cursor.fetchall.return_value = [{**self.item, "status": "done"}]
        self.assertFalse(await buttons.process_once(self.client))
        self.edit.assert_called_once()

    async def test_changed_person_identity_is_rechecked(self):
        self.cursor.fetchall.return_value = [{**self.item, "person_id": 41, "status": "done"}]
        self.assertTrue(await buttons.process_once(self.client))
        self.assertEqual(self.saved_states()[0][0], "done")

    async def test_global_wait_survives_restart_and_blocks_new_items(self):
        self.cursor.fetchone.side_effect = [{"acquired": 1}, {"waiting": 1}]
        self.assertFalse(await buttons.process_once(self.client))
        self.edit.assert_not_called()

    async def test_429_and_network_failure_leave_idempotent_edits_pending(self):
        for error, delay in (
            (errors.FloodWaitError(None, capture=25), 85),
            (TimeoutError(), 60),
        ):
            with self.subTest(error=type(error).__name__):
                self.cursor.reset_mock()
                self.cursor.fetchone.side_effect = [{"acquired": 1}, {"waiting": 0}]
                self.edit.side_effect = error
                with self.assertLogs(buttons.logger, level="WARNING"):
                    self.assertTrue(await buttons.process_once(self.client))
                self.assertEqual(self.saved_states()[0][0], "pending")
                self.assertTrue(any(len(call.args) > 1 and "next_request_at=DATE_ADD" in call.args[0]
                                    and call.args[1] == (delay,)
                                    for call in self.cursor.execute.call_args_list))

    async def test_unconfirmed_caption_is_reviewed_and_not_blindly_retried(self):
        self.edit.return_value = ("review", "CaptionNotConfirmed")
        with self.assertLogs(buttons.logger, level="WARNING"):
            await buttons.process_once(self.client)
        self.assertEqual(self.saved_states()[0][0], "review")
        self.cursor.fetchone.side_effect = [{"acquired": 1}, {"waiting": 0}]
        self.cursor.fetchall.return_value = [{**self.item, "status": "review"}]
        self.assertFalse(await buttons.process_once(self.client))
        self.edit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
