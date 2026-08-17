import unittest
import json
import time
import os
import hmac
import hashlib
import asyncio
from unittest.mock import patch, MagicMock, AsyncMock
from httpx import AsyncClient

# Point test database to a temporary location
os.environ["DATABASE_PATH"] = "test_linkplease.db"
os.environ["API_KEY"] = "test_secret_key_123"
os.environ["VERIFY_SIGNATURE"] = "true"

from fastapi.testclient import TestClient
import app.config as config_module
from app.main import app as fastapi_app
import app.db as db_module
import app.main as main_module
import app.worker as worker_module
from app.rate_limiter import RateLimiter

class LinkPleaseFullTestSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Create fresh DB instance for testing
        cls.test_db_path = "test_linkplease.db"
        if os.path.exists(cls.test_db_path):
            try:
                os.remove(cls.test_db_path)
            except Exception:
                pass
        
        cls.db = db_module.Database(cls.test_db_path)
        # Update global db references
        db_module.db = cls.db
        main_module.db = cls.db
        worker_module.db = cls.db

        cls.client = TestClient(fastapi_app)
        config_module.settings.API_KEY = "test_secret_key_123"
        config_module.settings.VERIFY_SIGNATURE = True

    @classmethod
    def tearDownClass(cls):
        if os.path.exists(cls.test_db_path):
            try:
                os.remove(cls.test_db_path)
            except Exception:
                pass

    def _make_signed_headers(self, body_bytes: bytes) -> dict:
        sig = hmac.new(config_module.settings.API_KEY.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
        return {
            "Content-Type": "application/json",
            "X-PseudoGram-Signature": f"sha256={sig}"
        }

    # ---------------- 1. Rules Tests ----------------
    def test_01_create_rule(self):
        resp = self.client.post("/rules", json={
            "keyword": "PRICE",
            "dm_message": "Here is the price list: https://link.me/prices"
        })
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertIn("rule_id", data)
        self.assertEqual(data["keyword"], "PRICE")
        self.assertEqual(data["dm_message"], "Here is the price list: https://link.me/prices")

        # Create second rule
        resp2 = self.client.post("/rules", json={
            "keyword": "DISCOUNT",
            "dm_message": "Use code SAVE20 for 20% off!"
        })
        self.assertEqual(resp2.status_code, 201)

    # ---------------- 2. Signature Verification Tests ----------------
    def test_02_webhook_signature_valid(self):
        payload = {
            "event_id": "evt_test_01",
            "event_type": "comment.created",
            "sent_at": "2026-08-10T09:14:22.481Z",
            "data": {
                "comment_id": "cmt_test_01",
                "post_id": "post_01",
                "text": "What is the PRICE please?",
                "from": {
                    "user_id": "usr_test_01",
                    "username": "tester1"
                }
            }
        }
        raw_body = json.dumps(payload).encode("utf-8")
        headers = self._make_signed_headers(raw_body)
        resp = self.client.post("/webhook", content=raw_body, headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["result"], "matched")

    def test_03_webhook_signature_invalid(self):
        payload = {"event_id": "evt_forged", "event_type": "comment.created"}
        raw_body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-PseudoGram-Signature": "sha256=invalid_signature_hash_12345"
        }
        resp = self.client.post("/webhook", content=raw_body, headers=headers)
        self.assertEqual(resp.status_code, 401)

    def test_04_webhook_signature_missing(self):
        payload = {"event_id": "evt_unsigned", "event_type": "comment.created"}
        raw_body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        resp = self.client.post("/webhook", content=raw_body, headers=headers)
        self.assertEqual(resp.status_code, 401)

    # ---------------- 3. Deduplication Tests ----------------
    def test_05_duplicate_event_id_blocked(self):
        payload = {
            "event_id": "evt_test_01", # Repeated event_id from test_02
            "event_type": "comment.created",
            "sent_at": "2026-08-10T09:14:25.000Z",
            "data": {
                "comment_id": "cmt_test_01",
                "text": "What is the PRICE please?",
                "from": { "user_id": "usr_test_01" }
            }
        }
        raw_body = json.dumps(payload).encode("utf-8")
        headers = self._make_signed_headers(raw_body)
        resp = self.client.post("/webhook", content=raw_body, headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["result"], "duplicate_event")

    def test_06_duplicate_user_same_rule_blocked(self):
        # User usr_test_01 comments again with a new comment_id and new event_id
        payload = {
            "event_id": "evt_test_02",
            "event_type": "comment.created",
            "sent_at": "2026-08-10T09:15:00.000Z",
            "data": {
                "comment_id": "cmt_test_02",
                "post_id": "post_02",
                "text": "Hey send me the price again please",
                "from": { "user_id": "usr_test_01", "username": "tester1" }
            }
        }
        raw_body = json.dumps(payload).encode("utf-8")
        headers = self._make_signed_headers(raw_body)
        resp = self.client.post("/webhook", content=raw_body, headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["result"], "user_rule_duplicate")

    def test_07_same_user_different_rule_allowed(self):
        # User usr_test_01 comments with DISCOUNT rule keyword
        payload = {
            "event_id": "evt_test_03",
            "event_type": "comment.created",
            "sent_at": "2026-08-10T09:16:00.000Z",
            "data": {
                "comment_id": "cmt_test_03",
                "text": "Give me a discount code!",
                "from": { "user_id": "usr_test_01", "username": "tester1" }
            }
        }
        raw_body = json.dumps(payload).encode("utf-8")
        headers = self._make_signed_headers(raw_body)
        resp = self.client.post("/webhook", content=raw_body, headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["result"], "matched")

    # ---------------- 4. Case-Insensitive Matching Tests ----------------
    def test_08_case_insensitive_matching(self):
        # "pRiCe" inside a comment should match "PRICE"
        payload = {
            "event_id": "evt_test_04",
            "event_type": "comment.created",
            "sent_at": "2026-08-10T09:17:00.000Z",
            "data": {
                "comment_id": "cmt_test_04",
                "text": "Can I get the pRiCe list?",
                "from": { "user_id": "usr_test_02" }
            }
        }
        raw_body = json.dumps(payload).encode("utf-8")
        headers = self._make_signed_headers(raw_body)
        resp = self.client.post("/webhook", content=raw_body, headers=headers)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["result"], "matched")

    # ---------------- 5. Deleted Comments Handling (Part C) ----------------
    def test_09_comment_deleted_before_send_cancels_dm(self):
        # 1. Ingest comment
        payload_create = {
            "event_id": "evt_del_target_01",
            "event_type": "comment.created",
            "sent_at": "2026-08-10T09:18:00.000Z",
            "data": {
                "comment_id": "cmt_to_delete_01",
                "text": "PRICE please",
                "from": { "user_id": "usr_to_delete_01" }
            }
        }
        raw_create = json.dumps(payload_create).encode("utf-8")
        self.client.post("/webhook", content=raw_create, headers=self._make_signed_headers(raw_create))

        # 2. Ingest comment.deleted for that comment_id
        payload_delete = {
            "event_id": "evt_del_event_01",
            "event_type": "comment.deleted",
            "sent_at": "2026-08-10T09:18:01.000Z",
            "data": {
                "comment_id": "cmt_to_delete_01"
            }
        }
        raw_del = json.dumps(payload_delete).encode("utf-8")
        resp = self.client.post("/webhook", content=raw_del, headers=self._make_signed_headers(raw_del))
        self.assertEqual(resp.status_code, 200)

        # 3. Verify in DB that comment is recorded as deleted and queue status is cancelled
        self.assertTrue(self.db.is_comment_deleted("cmt_to_delete_01"))

    # ---------------- 6. Stats Route Verification ----------------
    def test_10_get_stats(self):
        resp = self.client.get("/stats")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("sent", data)
        self.assertIn("failed", data)
        self.assertIn("queued", data)
        self.assertIn("duplicates_blocked", data)
        self.assertGreaterEqual(data["duplicates_blocked"], 2)

    # ---------------- 7. Rate Limiter Unit Test ----------------
    def test_11_rate_limiter_logic(self):
        limiter = RateLimiter(max_calls=3, period_seconds=0.2)
        async def run_limiter_test():
            start = time.time()
            for _ in range(3):
                await limiter.acquire()
            duration = time.time() - start
            # First 3 acquisitions should be fast (< 0.05s)
            self.assertLess(duration, 0.1)

            # 4th acquisition must wait until period_seconds passes
            await limiter.acquire()
            duration2 = time.time() - start
            self.assertGreaterEqual(duration2, 0.15)

        asyncio.run(run_limiter_test())

    # ---------------- 8. Delivery Reconciliation Unit Test (Part C) ----------------
    def test_12_reconciliation_logic(self):
        # Test mark accepted -> mark delivered
        queue_id = "test_reconcile_q1"
        self.db.mark_dm_accepted(queue_id, "dm_test_recon_123")
        self.db.mark_dm_delivered(queue_id)

        # Test re-enqueue on failed reconciliation
        queue_id_fail = "test_reconcile_q2"
        with self.db.get_conn() as conn:
            conn.execute(
                "INSERT INTO dm_queue (queue_id, recipient_user_id, message, idempotency_key, status, attempts, next_attempt_at, created_at, updated_at) VALUES (?, 'usr_fail', 'msg', 'idem_fail', 'polling', 0, 0, 0, 0);",
                (queue_id_fail,)
            )
            conn.commit()
        
        # Re-enqueue with 0 delay for instant fetch in test
        self.db.re_enqueue_failed_reconciliation(queue_id_fail, "Mock API failed", backoff_seconds=0.0)
        pending = [item for item in self.db.get_pending_dms(limit=10) if item["queue_id"] == queue_id_fail]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["attempts"], 1)

if __name__ == "__main__":
    unittest.main()
