import json
import unittest
from unittest.mock import MagicMock, patch

import venue_status
from customer_records import RecordConflict


class VenueStatusTests(unittest.TestCase):
    def setUp(self):
        venue_status._tables_ready = True

    def payload(self, **changes):
        return {
            "venue_id": 5,
            "status": "open",
            "revision": 0,
            "request_id": "a" * 32,
            "confirmed": True,
            **changes,
        }

    def test_initial_status_is_unconfirmed_except_for_paused_wuxiang(self):
        conn = MagicMock()
        venue_status._tables_ready = False
        try:
            with patch.object(venue_status, "get_conn", return_value=conn):
                venue_status.ensure_tables()
            seed = conn.cursor.return_value.__enter__.return_value.execute.call_args_list[-1].args[0]
            self.assertIn("(1,'unknown',0)", seed)
            self.assertIn("(5,'paused',0)", seed)
            self.assertIn("(6,'unknown',0)", seed)
            conn.commit.assert_called_once()
        finally:
            venue_status._tables_ready = True

    def test_only_admins_can_read_or_change_status(self):
        with patch.object(venue_status, "admin_ids", return_value={1}):
            with self.assertRaises(ValueError):
                venue_status._admin(2)
            venue_status._admin(1)

    def test_save_validates_scope_and_confirmation_before_database_access(self):
        with patch.object(venue_status, "_admin"), patch.object(venue_status, "get_conn") as get_conn:
            for changes in (
                {"venue_id": 7},
                {"venue_id": True},
                {"status": "closed"},
                {"status": "unknown"},
                {"confirmed": False},
                {"request_id": "invalid"},
            ):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    venue_status.save(self.payload(**changes), 1)
        get_conn.assert_not_called()

    def test_save_updates_status_and_writes_audit(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [
            None,
            {"status": "paused", "revision": 0},
        ]
        with patch.object(venue_status, "_admin"), patch.object(
            venue_status, "get_conn", return_value=conn
        ):
            result = venue_status.save(self.payload(), 1)

        self.assertEqual(result, {"ok": True, "revision": 1})
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any("UPDATE venue_operational_status" in sql for sql in statements))
        self.assertTrue(any("INSERT INTO venue_operational_status_audit" in sql for sql in statements))
        conn.commit.assert_called_once()

    def test_stale_revision_conflicts_without_saving(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [None, {"status": "paused", "revision": 1}]
        with patch.object(venue_status, "_admin"), patch.object(
            venue_status, "get_conn", return_value=conn
        ):
            with self.assertRaises(RecordConflict):
                venue_status.save(self.payload(), 1)
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()

    def test_matching_request_id_is_idempotent(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {
            "request_hash": venue_status.hashlib.sha256(
                json.dumps(self.payload(), sort_keys=True, ensure_ascii=True).encode()
            ).hexdigest(),
            "actor_id": 1,
        }
        with patch.object(venue_status, "_admin"), patch.object(
            venue_status, "get_conn", return_value=conn
        ):
            result = venue_status.save(self.payload(), 1)
        self.assertEqual(result, {"ok": True, "replayed": True})
        conn.commit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
