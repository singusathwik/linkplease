import unittest
import json
import time
import os
import hmac
import hashlib
import concurrent.futures
from fastapi.testclient import TestClient

os.environ["DATABASE_PATH"] = "test_burst.db"
os.environ["API_KEY"] = "burst_secret_key"
os.environ["VERIFY_SIGNATURE"] = "true"

import app.config as config_module
from app.main import app as fastapi_app
import app.db as db_module
import app.main as main_module
import app.worker as worker_module

class BurstSimulationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_db_path = "test_burst.db"
        if os.path.exists(cls.test_db_path):
            try:
                os.remove(cls.test_db_path)
            except Exception:
                pass
        
        cls.db = db_module.Database(cls.test_db_path)
        db_module.db = cls.db
        main_module.db = cls.db
        worker_module.db = cls.db

        cls.client = TestClient(fastapi_app)
        config_module.settings.API_KEY = "burst_secret_key"
        config_module.settings.VERIFY_SIGNATURE = True

        # Create standard rule: "PRICE"
        resp = cls.client.post("/rules", json={
            "keyword": "PRICE",
            "dm_message": "Price list here: https://link.me/pricing"
        })
        assert resp.status_code == 201

    @classmethod
    def tearDownClass(cls):
        if os.path.exists(cls.test_db_path):
            try:
                os.remove(cls.test_db_path)
            except Exception:
                pass

    def _send_payload(self, event_id: str, user_id: str, comment_id: str, text: str) -> int:
        payload = {
            "event_id": event_id,
            "event_type": "comment.created",
            "sent_at": "2026-08-10T09:14:22.000Z",
            "data": {
                "comment_id": comment_id,
                "post_id": "post_100",
                "text": text,
                "from": {
                    "user_id": user_id,
                    "username": f"user_{user_id}"
                }
            }
        }
        raw_body = json.dumps(payload).encode("utf-8")
        sig = hmac.new("burst_secret_key".encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-PseudoGram-Signature": f"sha256={sig}"
        }
        res = self.client.post("/webhook", content=raw_body, headers=headers)
        return res.status_code

    def test_500_events_burst_concurrency(self):
        # Generate 500 events:
        # 1. 300 unique base comments with "PRICE"
        # 2. 50 duplicate event_ids
        # 3. 50 duplicate user comments (new event_id, same user)
        # 4. 100 comments without matching keyword
        
        events_to_send = []
        for i in range(300):
            events_to_send.append((f"evt_base_{i}", f"usr_base_{i}", f"cmt_base_{i}", f"I want PRICE please #{i}"))

        # Send initial base batch concurrently (300 threads)
        start_time = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=25) as executor:
            futures = [executor.submit(self._send_payload, *e) for e in events_to_send]
            results_base = [f.result() for f in concurrent.futures.as_completed(futures)]
        
        # Now prepare the 200 follow-up events:
        followup_events = []
        # 50 duplicate event_ids
        for i in range(50):
            followup_events.append((f"evt_base_{i}", f"usr_other_{i}", f"cmt_dup_evt_{i}", "PRICE duplicate event"))
        # 50 same users commenting again
        for i in range(50):
            followup_events.append((f"evt_dup_user_{i}", f"usr_base_{i}", f"cmt_dup_usr_{i}", "PRICE again please"))
        # 100 comments without keyword
        for i in range(100):
            followup_events.append((f"evt_nomatch_{i}", f"usr_nomatch_{i}", f"cmt_nomatch_{i}", "Great post! Loving the vibe."))

        with concurrent.futures.ThreadPoolExecutor(max_workers=25) as executor:
            futures = [executor.submit(self._send_payload, *e) for e in followup_events]
            results_followup = [f.result() for f in concurrent.futures.as_completed(futures)]

        total_duration = time.time() - start_time
        print(f"\n[Burst Test] Completed 500 concurrent events in {total_duration:.2f}s.")

        # Every request returned 200 OK
        self.assertEqual(len(results_base) + len(results_followup), 500)
        self.assertTrue(all(code == 200 for code in results_base + results_followup))

        # Check /stats
        stats_resp = self.client.get("/stats")
        self.assertEqual(stats_resp.status_code, 200)
        stats = stats_resp.json()
        print(f"[Burst Test Stats Result]: {stats}")

        # Verification:
        self.assertEqual(stats["queued"], 300)
        self.assertEqual(stats["duplicates_blocked"], 100)
        self.assertEqual(stats["failed"], 0)

if __name__ == "__main__":
    unittest.main()
