import unittest
from unittest.mock import patch
import uuid

import pymysql

from db import get_conn
from customer_records import RecordConflict
import link_registry


class LinkRegistryTests(unittest.TestCase):
    def payload(self, **changes):
        return {
            "link_key": "contact.haotian",
            "label": "联系昊天",
            "url": "https://t.me/haotian_new_contact",
            "revision": 0,
            "request_id": "b" * 32,
            "confirmed": True,
            **changes,
        }

    def test_seed_urls_and_labels(self):
        urls = [item[5] for item in link_registry.SEED_LINKS]
        self.assertTrue(all(url.startswith("https://t.me/") for url in urls))
        entries = link_registry.seed_map()
        for key, label, url in (
            ("nav.page", "导航首页", "https://t.me/haotianyl99988866"),
            ("venue.menu", "西港会所", "https://t.me/wnshs01"),
            ("delivery.menu", "西港外送", "https://t.me/qihaogg01"),
        ):
            self.assertEqual((entries[key]["label"], entries[key]["url"]), (label, url))
        self.assertEqual(entries["nav.home"]["label"], "西港导航")

    def test_invalid_save_is_rejected_before_database_access(self):
        with patch.object(link_registry, "_admin"), patch.object(link_registry, "get_conn") as get_conn_mock:
            for changes in (
                {"link_key": "missing"},
                {"confirmed": False},
                {"request_id": "invalid"},
                {"url": "http://t.me/haotian99988866"},
                {"url": "javascript:alert(1)"},
                {"label": ""},
                {"label": "a" * 33},
            ):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    link_registry.save(self.payload(**changes), 1)
        get_conn_mock.assert_not_called()

    def test_local_debug_actor_is_allowed_only_when_debug_enabled(self):
        with patch.object(link_registry, "admin_ids", return_value={1}):
            with patch.dict("os.environ", {"LOCAL_ADMIN_DEBUG": "0"}):
                with self.assertRaises(ValueError):
                    link_registry.overview(-1)
            with patch.dict("os.environ", {"LOCAL_ADMIN_DEBUG": "1"}), \
                    patch.object(link_registry, "snapshot", return_value=link_registry.seed_map()):
                result = link_registry.overview(-1)
        self.assertTrue(result["links"])
        self.assertEqual(result["groups"][0]["key"], "contact")

    def test_snapshot_falls_back_to_seed_when_database_fails(self):
        link_registry.invalidate_cache()
        with patch.object(link_registry, "ensure_tables", side_effect=RuntimeError("db down")), \
                self.assertLogs("link_registry", level="ERROR"):
            data = link_registry.snapshot()
            self.assertEqual(link_registry.label("bot.main"), "昊天机器人")
        self.assertEqual(data["contact.haotian"]["url"], "https://t.me/haotian99988866")


class LinkRegistryDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = get_conn()
        cls.database = "test_links_" + uuid.uuid4().hex[:12]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(
                host=cls.root.host, port=cls.root.port, user=cls.root.user,
                password=cls.root.password, database=cls.database, charset="utf8mb4",
                cursorclass=pymysql.cursors.DictCursor, connect_timeout=10,
            )

        cls.connect = staticmethod(connect)
        patcher = patch.object(link_registry, "get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        admin = patch.object(link_registry, "admin_ids", return_value={1})
        admin.start()
        cls.addClassCleanup(admin.stop)
        link_registry._tables_ready = False
        link_registry.ensure_tables()

    @classmethod
    def cleanup_database(cls):
        with cls.root.cursor() as cur:
            cur.execute(f"DROP DATABASE `{cls.database}`")
        cls.root.close()

    def setUp(self):
        link_registry._tables_ready = True
        link_registry.invalidate_cache()
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM managed_link_audit")
                cur.execute("DELETE FROM managed_links")
            conn.commit()
        finally:
            conn.close()
        link_registry._tables_ready = False
        link_registry.ensure_tables()
        link_registry.invalidate_cache()

    def test_save_updates_url_and_writes_audit_without_touching_other_links(self):
        before = link_registry.url("bot.main")
        result = link_registry.save({
            "link_key": "contact.haotian",
            "label": "联系昊天",
            "url": "https://t.me/haotian_new_contact",
            "revision": 0,
            "request_id": "c" * 32,
            "confirmed": True,
        }, 1)
        self.assertEqual(result, {"ok": True, "revision": 1})
        self.assertEqual(link_registry.url("contact.haotian"), "https://t.me/haotian_new_contact")
        self.assertEqual(link_registry.url("bot.main"), before)
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT before_url, after_url FROM managed_link_audit")
                row = cur.fetchone()
        finally:
            conn.close()
        self.assertEqual(row["before_url"], "https://t.me/haotian99988866")
        self.assertEqual(row["after_url"], "https://t.me/haotian_new_contact")

    def test_stale_revision_conflicts(self):
        with self.assertRaises(RecordConflict):
            link_registry.save({
                "link_key": "contact.haotian",
                "label": "联系昊天",
                "url": "https://t.me/haotian_new_contact",
                "revision": 3,
                "request_id": "d" * 32,
                "confirmed": True,
            }, 1)

    def test_duplicate_url_can_be_saved_with_independent_label(self):
        result = link_registry.save({
            "link_key": "contact.haotian",
            "label": "联系昊天",
            "url": "https://t.me/haotianzhaopian_bot",
            "revision": 0,
            "request_id": "e" * 32,
            "confirmed": True,
        }, 1)
        self.assertEqual(result["revision"], 1)
        self.assertEqual(link_registry.url("contact.haotian"), link_registry.url("bot.main"))
        self.assertEqual(link_registry.label("contact.haotian"), "联系昊天")
        self.assertEqual(link_registry.label("bot.main"), "昊天机器人")

    def test_legacy_unique_index_is_removed_before_seeding(self):
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM managed_links")
                cur.execute("ALTER TABLE managed_links ADD UNIQUE KEY managed_links_url (url)")
            conn.commit()
        finally:
            conn.close()
        link_registry._tables_ready = False
        link_registry.ensure_tables()
        link_registry.invalidate_cache()
        self.assertEqual(link_registry.url("nav.page"), link_registry.url("nav.home"))
        self.assertEqual(link_registry.url("venue.menu"), link_registry.url("venue.home"))
        self.assertEqual(link_registry.url("delivery.menu"), link_registry.url("delivery.home"))
