from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import uuid

import pymysql
from telethon import errors, types
from telethon.extensions import BinaryReader

import check_alerts
import check_alert_ingest as ingest
import api_server
from db import get_conn
from service_ingest import ServiceStore


class CheckAlertTests(unittest.TestCase):
    def test_navigation_only_maps_menu_keys_even_when_other_urls_match(self):
        rows = (
            (("activity", "https://t.me/activity", "", "primary"),),
            (("外送", "https://t.me/shared", "", "success"),
             ("福利", "https://t.me/shared", "", "primary"),
             ("会所", "https://t.me/venue_menu", "", "success")),
        )
        layout = (
            (("activity", "", "primary"),),
            (("delivery.menu", "", "success"), ("welfare", "", "primary"),
             ("venue.menu", "", "success")),
        )
        urls = {"delivery.home": "https://t.me/delivery_home",
                "venue.home": "https://t.me/venue_home"}
        with patch.object(ingest, "MAIN_LAYOUT", layout), \
                patch.object(ingest, "button_rows", return_value=rows), \
                patch.object(ingest, "link_url", side_effect=urls.__getitem__):
            buttons = ingest.navigation_buttons()
        self.assertEqual([button.type.url for button in buttons[0]],
                         ["https://t.me/delivery_home", "https://t.me/shared",
                          "https://t.me/venue_home"])

    def test_navigation_matches_telegram_decoded_button_styles(self):
        markup = types.ReplyInlineMarkup(rows=[
            types.KeyboardButtonRow(buttons=row) for row in ingest.navigation_buttons()])
        with BinaryReader(bytes(markup)) as reader:
            decoded = reader.tgread_object()
        self.assertTrue(ingest.navigation_matches(decoded))

    def test_media_verification_uses_stable_identity(self):
        first = types.MessageMediaDocument(document=types.DocumentEmpty(id=42), ttl_seconds=1)
        refreshed = types.MessageMediaDocument(document=types.DocumentEmpty(id=42), ttl_seconds=2)
        other = types.MessageMediaDocument(document=types.DocumentEmpty(id=43))
        self.assertEqual(ingest.media_identity(first), ingest.media_identity(refreshed))
        self.assertNotEqual(ingest.media_identity(first), ingest.media_identity(other))

    def test_scope_and_text_cleanup_keep_map_and_dates(self):
        body = "📍西港查车\n12月5日晚上\n电话：+855 12 345 678\n联系 @some_contact"
        self.assertTrue(check_alerts.relevant(body))
        self.assertTrue(check_alerts.relevant("西港附近有移民局检查"))
        self.assertTrue(check_alerts.relevant("今晚有检查"))
        self.assertTrue(check_alerts.relevant("公司检查员工考勤"))
        self.assertFalse(check_alerts.relevant("博彩平台广告"))
        self.assertEqual(check_alerts.clean_body(body), "📍西港查车\n12月5日晚上")
        url = "https://maps.google.com/maps?q=10.612647077272,103.51711059498"
        self.assertEqual(check_alerts.clean_body(f"位置：{url}"), f"位置：{url}")

    def test_hidden_links_are_removed_but_hidden_map_is_retained(self):
        text = "🚗查车 地图 联系我们"
        def entity(value, url):
            return types.MessageEntityTextUrl(
                offset=len(text[:text.index(value)].encode("utf-16-le")) // 2,
                length=len(value.encode("utf-16-le")) // 2, url=url)
        clean = check_alerts.clean_body(text, [
            entity("地图", "https://maps.google.com/maps?q=10.6,103.5"),
            entity("联系我们", "https://t.me/example"),
        ])
        self.assertIn("https://maps.google.com/maps?q=10.6,103.5", clean)
        self.assertNotIn("联系我们", clean)

    def test_explicit_police_building_operations_are_relevant(self):
        for text in (
            "#群友爆料：距离金边这个公寓 被警察占领了 现在不准人下楼了 住这里的兄弟注意‼️",
            "警方突查公寓",
            "警察封楼，暂时不准下楼",
            "憲兵封鎖酒店",
            "警方搜查宿舍",
            "#网友投稿 某公寓2 很多宪兵 请注意❗️",
            "附近有警察，请大家注意",
            "西港今晚查房",
            "很多宪兵参加庆典",
            "警察在公寓门口吃饭",
            "现场有警力",
        ):
            with self.subTest(text=text):
                self.assertTrue(check_alerts.relevant(text))
        for text in (
            "公寓出租，欢迎看房",
            "酒店重新装修，暂不营业",
            "公寓今晚不准下楼",
        ):
            with self.subTest(text=text):
                self.assertFalse(check_alerts.relevant(text))

    def test_explicit_police_checks_of_business_premises(self):
        for text in (
            "十几个警察在查搞金融的公司",
            "警方正在查附近的商铺",
            "某公司被警察查了",
            "憲兵查一家店舖",
        ):
            with self.subTest(text=text):
                self.assertTrue(check_alerts.relevant(text))
        self.assertTrue(check_alerts.relevant("警察到公司门口吃饭"))
        self.assertTrue(check_alerts.relevant("警察到商铺购物"))
        self.assertFalse(check_alerts.relevant("警方提醒查询公司注册资料"))

    def test_authorized_start_is_cambodia_midnight(self):
        self.assertEqual(check_alerts.START_AT, datetime(2026, 12, 4, 17, tzinfo=timezone.utc))

    def test_api_exposes_catalog_and_restricts_tenant_media(self):
        client = api_server.app.test_client()
        data = {"items": [], "total": 0, "page": 1, "pages": 1}
        with patch.object(check_alerts, "catalog", return_value=data):
            response = client.post("/webhook", json={"action": "get_check_alerts", "page": 1})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json, data)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(client.get("/check-alert-media/1/0?tenant=example").status_code, 403)


class CheckAlertWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_explicit_geo_reply_is_used(self):
        store = SimpleNamespace(request=lambda operation: operation())
        reader = SimpleNamespace(get_messages=AsyncMock())
        source = SimpleNamespace(id=ingest.SOURCE_ID)
        message = SimpleNamespace(reply_to=SimpleNamespace(reply_to_msg_id=10, reply_to_peer_id=None))
        parent = SimpleNamespace(
            noforwards=False, date=check_alerts.START_AT,
            media=types.MessageMediaGeo(geo=types.GeoPoint(long=103.5, lat=10.6, access_hash=0)))
        reader.get_messages.return_value = parent
        self.assertEqual(await ingest.reply_map(reader, source, [message], store),
                         "https://maps.google.com/maps?q=10.6,103.5")
        parent.noforwards = True
        self.assertEqual(await ingest.reply_map(reader, source, [message], store), "")
        parent.noforwards = False
        parent.date -= timedelta(seconds=1)
        self.assertEqual(await ingest.reply_map(reader, source, [message], store), "")
        message.reply_to = None
        self.assertEqual(await ingest.reply_map(reader, source, [message], store), "")

    async def test_publishes_cleaned_notice_with_original_time_and_enables_after_send(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        ingest.prepare_navigation(store)
        store.enqueue(ingest.SOURCE_ID, ingest.QUEUE, [10], check_alerts.START_AT.timestamp(), is_backfill=True)
        job = store.pending(ingest.SOURCE_ID, ingest.QUEUE)
        message = SimpleNamespace(id=10, noforwards=False, date=check_alerts.START_AT,
                                  grouped_id=None, message="西港查车\n电话：+855 12 345 678",
                                  entities=[], media=None, reply_to=None)
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=SimpleNamespace(id=ingest.SOURCE_ID, noforwards=False)),
                                 get_messages=AsyncMock(return_value=[message]))
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=25)))
        async def request(operation):
            return await operation()
        store.request = request
        with patch.object(check_alerts, "save") as save, patch.object(check_alerts, "enable") as enable:
            await ingest.publish(reader, bot, SimpleNamespace(id=ingest.SOURCE_ID),
                                 SimpleNamespace(id=ingest.TARGET_ID), store, job)
            body = bot.send_message.call_args.args[1]
            self.assertIn("【历史补录】", body)
            self.assertIn("2026-12-05 00:00", body)
            self.assertNotIn("855", body)
            self.assertTrue(ingest.navigation_matches(types.ReplyInlineMarkup(rows=[
                types.KeyboardButtonRow(buttons=row) for row in bot.send_message.call_args.kwargs["buttons"]])))
            self.assertEqual(save.call_args.args[2], "西港查车")
            enable.assert_called_once()
        row = store.connection.execute("SELECT status,result_ids FROM jobs").fetchone()
        self.assertEqual(row["status"], "indexed")
        self.assertEqual(row["result_ids"], "[25]")

    async def test_publishes_map_before_notice_and_replies_text_to_map(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        ingest.prepare_navigation(store)
        store.enqueue(ingest.SOURCE_ID, ingest.QUEUE, [10], check_alerts.START_AT.timestamp())
        job = store.pending(ingest.SOURCE_ID, ingest.QUEUE)
        body = "西港查车\nhttps://maps.google.com/maps?q=10.6,103.5"
        message = SimpleNamespace(id=10, noforwards=False, date=check_alerts.START_AT,
                                  grouped_id=None, message=body, entities=[], media=None, reply_to=None)
        reader = SimpleNamespace(
            get_entity=AsyncMock(return_value=SimpleNamespace(id=ingest.SOURCE_ID, noforwards=False)),
            get_messages=AsyncMock(return_value=[message]),
        )
        sent_order = []

        async def send_map(*args, **kwargs):
            sent_order.append(("map", args, kwargs))
            return SimpleNamespace(id=30)

        async def send_text(*args, **kwargs):
            sent_order.append(("text", args, kwargs))
            return SimpleNamespace(id=31)

        bot = SimpleNamespace(send_file=send_map, send_message=send_text)

        async def request(operation):
            return await operation()

        store.request = request
        with patch.object(check_alerts, "save"), patch.object(check_alerts, "enable"):
            await ingest.publish(reader, bot, SimpleNamespace(id=ingest.SOURCE_ID),
                                 SimpleNamespace(id=ingest.TARGET_ID), store, job)

        self.assertEqual([item[0] for item in sent_order], ["map", "text"])
        self.assertIsInstance(sent_order[0][1][1], types.InputMediaGeoPoint)
        self.assertNotIn("reply_to", sent_order[0][2])
        self.assertEqual(sent_order[1][2]["reply_to"], 30)
        self.assertEqual(store.connection.execute(
            "SELECT status,result_id,reply_id FROM check_alert_maps").fetchone()[:],
            ("sent", 30, 0))
        row = store.connection.execute("SELECT status,result_ids FROM jobs").fetchone()
        self.assertEqual(row["status"], "indexed")
        self.assertEqual(row["result_ids"], "[30, 31]")

    async def test_album_posts_text_with_buttons_separately(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        ingest.prepare_navigation(store)
        store.enqueue(ingest.SOURCE_ID, ingest.QUEUE, [10, 11], check_alerts.START_AT.timestamp())
        job = store.pending(ingest.SOURCE_ID, ingest.QUEUE)
        report = "距离金边这个公寓被警察占领了，现在不准人下楼了"
        caption = report + "\n电话：+855 12 345 678\n联系 @some_contact\n邮箱：tips@example.com"
        messages = [SimpleNamespace(id=ident, noforwards=False, date=check_alerts.START_AT,
                    grouped_id=7, message=caption if ident == 10 else "", entities=[],
                    media=object(), photo=ident == 10, video=ident == 11, gif=False, reply_to=None)
                    for ident in (10, 11)]
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=SimpleNamespace(id=ingest.SOURCE_ID, noforwards=False)),
                                 get_messages=AsyncMock(return_value=messages))
        bot = SimpleNamespace(send_file=AsyncMock(return_value=[SimpleNamespace(id=25), SimpleNamespace(id=26)]),
                              send_message=AsyncMock(return_value=SimpleNamespace(id=27)))
        async def request(operation):
            return await operation()
        store.request = request
        media = [{"filename": "2-10.jpg"}, {"filename": "2-11.mp4"}]
        with patch.object(ingest, "complete_album", AsyncMock(return_value=messages)), \
                patch.object(ingest, "download_post_media", AsyncMock(return_value=media)), \
                patch.object(check_alerts, "save") as save, patch.object(check_alerts, "enable"):
            await ingest.publish(reader, bot, SimpleNamespace(id=ingest.SOURCE_ID),
                                 SimpleNamespace(id=ingest.TARGET_ID), store, job)
        self.assertEqual(bot.send_file.call_args.kwargs["caption"], ["", ""])
        self.assertNotIn("buttons", bot.send_file.call_args.kwargs)
        self.assertEqual(save.call_args.args[2], report)
        self.assertEqual(save.call_args.args[3], media)
        self.assertIn(report, bot.send_message.call_args.args[1])
        for contact in ("855", "some_contact", "tips@example.com"):
            self.assertNotIn(contact, bot.send_message.call_args.args[1])
        self.assertEqual(len(bot.send_message.call_args.kwargs["buttons"]), 3)
        self.assertEqual(store.connection.execute(
            "SELECT message_id,status FROM check_alert_navigation").fetchone()[:], (27, "done"))

    async def test_single_photo_has_buttons_on_photo(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        ingest.prepare_navigation(store)
        store.enqueue(ingest.SOURCE_ID, ingest.QUEUE, [10], check_alerts.START_AT.timestamp())
        job = store.pending(ingest.SOURCE_ID, ingest.QUEUE)
        message = SimpleNamespace(id=10, noforwards=False, date=check_alerts.START_AT, grouped_id=None,
                                  message="西港查车", entities=[], media=object(), photo=True,
                                  video=False, gif=False, reply_to=None)
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=SimpleNamespace(id=ingest.SOURCE_ID, noforwards=False)),
                                 get_messages=AsyncMock(return_value=[message]))
        bot = SimpleNamespace(send_file=AsyncMock(return_value=SimpleNamespace(id=25)))
        async def request(operation):
            return await operation()
        store.request = request
        with patch.object(ingest, "download_post_media", AsyncMock(return_value=[{"filename": "2-10.jpg"}])), \
                patch.object(check_alerts, "save"), patch.object(check_alerts, "enable"):
            await ingest.publish(reader, bot, SimpleNamespace(id=ingest.SOURCE_ID),
                                 SimpleNamespace(id=ingest.TARGET_ID), store, job)
        self.assertIn("西港查车", bot.send_file.call_args.kwargs["caption"])
        self.assertEqual(len(bot.send_file.call_args.kwargs["buttons"]), 3)

    async def test_existing_navigation_only_edits_unmodified_non_album_messages(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_navigation(store)
        store.enqueue(ingest.SOURCE_ID, ingest.QUEUE, [10], check_alerts.START_AT.timestamp())
        job = store.pending(ingest.SOURCE_ID, ingest.QUEUE)
        store.update(job, "indexed", result_ids=[25])
        ingest.queue_navigation(store, ingest.SOURCE_ID)
        nav = store.connection.execute("SELECT * FROM check_alert_navigation").fetchone()
        original = SimpleNamespace(id=25, grouped_id=None, fwd_from=None, reply_markup=None,
                                   message="原文", entities=[], media=None)
        markup = types.ReplyInlineMarkup(rows=[
            types.KeyboardButtonRow(buttons=row) for row in ingest.navigation_buttons()])
        updated = SimpleNamespace(message="原文", entities=[], media=None, reply_markup=markup)
        bot = AsyncMock()
        bot.get_messages = AsyncMock(side_effect=[original, updated])
        bot.get_input_entity = AsyncMock(return_value=types.InputPeerChannel(1, 2))
        bot.build_reply_markup = lambda buttons: markup
        async def request(operation):
            return await operation()
        store.request = request
        await ingest.update_navigation(bot, "target", store, nav)
        edit = bot.call_args.args[0]
        self.assertIsNone(edit.message)
        self.assertIsNone(edit.media)
        self.assertTrue(ingest.navigation_matches(edit.reply_markup))
        self.assertEqual(store.connection.execute(
            "SELECT status FROM check_alert_navigation").fetchone()[0], "done")
        self.assertGreater(store.connection.execute(
            "SELECT value FROM service_settings WHERE key='navigation_not_before'").fetchone()[0], 0)
        urls = [button.type.url for row in markup.rows for button in row.buttons]
        self.assertEqual(urls[:3], ["https://t.me/qihaogg01", "https://t.me/cryymk", "https://t.me/wnshs01"])

    async def test_existing_album_or_custom_buttons_are_not_overwritten(self):
        custom = types.ReplyInlineMarkup(rows=[
            types.KeyboardButtonRow(buttons=[ingest.Button.url("其他", "https://t.me/example")])])
        for album, markup in ((5, None), (None, custom)):
            store = ServiceStore(":memory:")
            self.addCleanup(store.close)
            ingest.prepare_navigation(store)
            with store.connection:
                store.connection.execute(
                    "INSERT INTO check_alert_navigation(job_key,message_id) VALUES('10',25)")
            nav = store.connection.execute("SELECT * FROM check_alert_navigation").fetchone()
            message = SimpleNamespace(id=25, grouped_id=album, fwd_from=None, reply_markup=markup)
            bot = AsyncMock()
            bot.get_messages = AsyncMock(return_value=message)
            async def request(operation):
                return await operation()
            store.request = request
            await ingest.update_navigation(bot, "target", store, nav)
            bot.assert_not_called()
            self.assertEqual(store.connection.execute(
                "SELECT status FROM check_alert_navigation").fetchone()[0], "skipped")

    async def test_interrupted_navigation_edits_are_not_retried(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_navigation(store)
        with store.connection:
            store.connection.execute(
                "INSERT INTO check_alert_navigation(job_key,message_id,status) VALUES('10',25,'editing')")
        ingest.prepare_navigation(store)
        self.assertEqual(store.connection.execute(
            "SELECT status FROM check_alert_navigation").fetchone()[0], "uncertain")

    async def test_ambiguous_send_stays_disabled_and_is_not_resent_on_recovery(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        store.enqueue(ingest.SOURCE_ID, ingest.QUEUE, [10], check_alerts.START_AT.timestamp())
        job = store.pending(ingest.SOURCE_ID, ingest.QUEUE)
        message = SimpleNamespace(id=10, noforwards=False, date=check_alerts.START_AT,
                                  grouped_id=None, message="西港查车", entities=[], media=None,
                                  reply_to=None)
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=SimpleNamespace(id=ingest.SOURCE_ID, noforwards=False)),
                                 get_messages=AsyncMock(return_value=[message]))
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError("unknown result")))
        async def request(operation):
            return await operation()
        store.request = request
        with patch.object(check_alerts, "save") as save, patch.object(check_alerts, "enable") as enable:
            with self.assertRaises(TimeoutError):
                await ingest.publish(reader, bot, SimpleNamespace(id=ingest.SOURCE_ID),
                                     SimpleNamespace(id=ingest.TARGET_ID), store, job)
            save.assert_called_once()
            enable.assert_not_called()
        store.recover()
        row = store.connection.execute("SELECT status FROM jobs").fetchone()
        self.assertEqual(row["status"], "uncertain")
        self.assertIsNone(store.pending(ingest.SOURCE_ID, ingest.QUEUE))

    async def test_map_reply_is_deduplicated_and_linked_to_notice(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        job = {"job_key": "10"}
        body = "查车 https://maps.google.com/maps?q=10.6,103.5"
        ingest.enqueue_maps(store, job, body, [25])
        ingest.enqueue_maps(store, job, body, [25])
        row = store.connection.execute("SELECT * FROM check_alert_maps").fetchone()
        bot = SimpleNamespace(send_file=AsyncMock(return_value=SimpleNamespace(id=30)))
        async def request(operation):
            return await operation()
        store.request = request
        await ingest.publish_map(bot, "target", store, row)
        media = bot.send_file.call_args.args[1]
        self.assertIsInstance(media, types.InputMediaGeoPoint)
        self.assertEqual((media.geo_point.lat, media.geo_point.long), (10.6, 103.5))
        self.assertEqual(bot.send_file.call_args.kwargs["reply_to"], 25)
        self.assertEqual(store.connection.execute("SELECT status,result_id FROM check_alert_maps").fetchone()[:],
                         ("sent", 30))
        self.assertEqual(store.connection.execute("SELECT COUNT(*) FROM check_alert_maps").fetchone()[0], 1)

    async def test_recovery_stops_unsent_map_first_cards_after_partial_publish(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        store.enqueue(ingest.SOURCE_ID, ingest.QUEUE, [10], check_alerts.START_AT.timestamp())
        job = store.pending(ingest.SOURCE_ID, ingest.QUEUE)
        store.update(job, "sending", result_ids=[30])
        ingest.enqueue_maps(
            store, job,
            "https://maps.google.com/maps?q=10.6,103.5\n"
            "https://maps.google.com/maps?q=10.7,103.6",
            [], before_notice=True,
        )
        with store.connection:
            store.connection.execute(
                "UPDATE check_alert_maps SET status='sending' WHERE rowid=("
                "SELECT MIN(rowid) FROM check_alert_maps)",
            )

        store.recover()
        ingest.prepare_maps(store)
        statuses = [row[0] for row in store.connection.execute(
            "SELECT status FROM check_alert_maps ORDER BY rowid",
        ).fetchall()]
        self.assertEqual(statuses, ["uncertain", "uncertain"])

    async def test_map_uncertain_send_is_not_resent(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        ingest.enqueue_maps(store, {"job_key": "10"},
                            "https://maps.google.com/maps?q=10.6,103.5", [25])
        row = store.connection.execute("SELECT * FROM check_alert_maps").fetchone()
        bot = SimpleNamespace(send_file=AsyncMock(side_effect=TimeoutError("unknown result")))
        async def request(operation):
            return await operation()
        store.request = request
        with self.assertRaises(TimeoutError):
            await ingest.publish_map(bot, "target", store, row)
        ingest.prepare_maps(store)
        row = store.connection.execute("SELECT status FROM check_alert_maps").fetchone()
        self.assertEqual(row["status"], "uncertain")

    async def test_map_flood_wait_can_retry_without_duplicate(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        ingest.enqueue_maps(store, {"job_key": "10"},
                            "https://maps.google.com/maps?q=10.6,103.5", [25])
        row = store.connection.execute("SELECT * FROM check_alert_maps").fetchone()
        bot = SimpleNamespace(send_file=AsyncMock(side_effect=errors.FloodWaitError(None, 10)))
        async def request(operation):
            return await operation()
        store.request = request
        with self.assertRaises(errors.FloodWaitError):
            await ingest.publish_map(bot, "target", store, row)
        self.assertEqual(store.connection.execute("SELECT status FROM check_alert_maps").fetchone()[0], "queued")

    async def test_existing_notice_is_scanned_once_and_short_map_is_not_guessed(self):
        store = ServiceStore(":memory:")
        self.addCleanup(store.close)
        ingest.prepare_maps(store)
        store.enqueue(ingest.SOURCE_ID, ingest.QUEUE, [10], check_alerts.START_AT.timestamp())
        job = store.pending(ingest.SOURCE_ID, ingest.QUEUE)
        store.update(job, "indexed", result_ids=[25])
        source = SimpleNamespace(id=ingest.SOURCE_ID)
        with patch.object(check_alerts, "indexed_body", return_value="https://maps.app.goo.gl/example") as load:
            await ingest.restore_maps(store, source)
            await ingest.restore_maps(store, source)
            load.assert_called_once()
        self.assertEqual(store.connection.execute("SELECT COUNT(*) FROM check_alert_maps").fetchone()[0], 0)


class CheckAlertDatabaseTests(unittest.TestCase):
    def test_only_sent_records_are_visible_and_include_media_and_map(self):
        root = get_conn()
        database = "test_check_alerts_" + uuid.uuid4().hex[:16]
        with root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4")

        def cleanup():
            with root.cursor() as cur:
                cur.execute(f"DROP DATABASE `{database}`")
            root.close()
        self.addCleanup(cleanup)

        def connect():
            return pymysql.connect(host=root.host, port=root.port, user=root.user, password=root.password,
                                   database=database, charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)
        with patch.object(check_alerts, "get_conn", side_effect=connect):
            check_alerts.ensure_tables()
            body = "西港查车\nhttps://maps.google.com/maps?q=10.6,103.5"
            check_alerts.save("source:10", [10], body,
                              [{"kind": "photo", "filename": "2-10.jpg"}], check_alerts.START_AT)
            self.assertEqual(check_alerts.catalog()["total"], 0)
            check_alerts.enable("source:10")
            data = check_alerts.catalog()
            self.assertEqual(data["total"], 1)
            ident = data["items"][0]["id"]
            detail = check_alerts.detail(ident)
            self.assertEqual(detail["media"][0]["url"], f"/check-alert-media/{ident}/0")
            self.assertEqual(detail["maps"][0]["url"], "https://maps.google.com/maps?q=10.6,103.5")
            self.assertEqual(check_alerts.media_file(ident, 0)["filename"], "2-10.jpg")
            with self.assertRaises(ValueError):
                check_alerts.save("old", [11], body, [], check_alerts.START_AT - timedelta(seconds=1))
