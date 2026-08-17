import sqlite3
import time
import os
import json
from typing import Optional, List, Dict, Any, Tuple
from app.config import settings

def get_db_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or settings.DATABASE_PATH
    conn = sqlite3.connect(path, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    return conn

class Database:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or settings.DATABASE_PATH
        self.init_db()

    def get_conn(self) -> sqlite3.Connection:
        return get_db_connection(self.db_path)

    def init_db(self):
        with self.get_conn() as conn:
            # Rules table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS rules (
                    rule_id TEXT PRIMARY KEY,
                    keyword TEXT NOT NULL,
                    dm_message TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_created ON rules(created_at);")

            # Webhook Events table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS webhook_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    sent_at TEXT,
                    comment_id TEXT,
                    user_id TEXT,
                    username TEXT,
                    text TEXT,
                    post_id TEXT,
                    raw_json TEXT,
                    received_at REAL NOT NULL,
                    status TEXT NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_comment_id ON webhook_events(comment_id);")

            # User-Rule Deliveries table (guarantees a user is never DMed twice for the same rule)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_rule_deliveries (
                    user_id TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    first_comment_id TEXT,
                    queue_id TEXT,
                    dm_id TEXT,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (user_id, rule_id)
                );
            """)

            # Deleted comments table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS deleted_comments (
                    comment_id TEXT PRIMARY KEY,
                    deleted_at REAL NOT NULL
                );
            """)

            # DM Queue table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS dm_queue (
                    queue_id TEXT PRIMARY KEY,
                    recipient_user_id TEXT NOT NULL,
                    message TEXT NOT NULL,
                    comment_id TEXT,
                    rule_id TEXT,
                    idempotency_key TEXT UNIQUE,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 8,
                    next_attempt_at REAL NOT NULL,
                    last_error TEXT,
                    dm_id TEXT,
                    poll_attempts INTEGER NOT NULL DEFAULT 0,
                    next_poll_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_status_next ON dm_queue(status, next_attempt_at);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_polling ON dm_queue(status, next_poll_at);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_comment_id ON dm_queue(comment_id);")

            # Stats counters table (atomic increment for high throughput)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS stats_counters (
                    metric_key TEXT PRIMARY KEY,
                    metric_value INTEGER NOT NULL DEFAULT 0
                );
            """)
            for key in ["duplicates_blocked"]:
                conn.execute(
                    "INSERT OR IGNORE INTO stats_counters (metric_key, metric_value) VALUES (?, 0);",
                    (key,)
                )
            conn.commit()

    # --- Rules Operations ---
    def create_rule(self, rule_id: str, keyword: str, dm_message: str) -> Dict[str, Any]:
        now = time.time()
        with self.get_conn() as conn:
            conn.execute(
                "INSERT INTO rules (rule_id, keyword, dm_message, created_at) VALUES (?, ?, ?, ?);",
                (rule_id, keyword, dm_message, now)
            )
            conn.commit()
        return {"rule_id": rule_id, "keyword": keyword, "dm_message": dm_message}

    def get_rules(self) -> List[Dict[str, Any]]:
        with self.get_conn() as conn:
            cursor = conn.execute("SELECT rule_id, keyword, dm_message, created_at FROM rules ORDER BY created_at ASC;")
            return [dict(row) for row in cursor.fetchall()]

    def delete_rule(self, rule_id: str) -> bool:
        with self.get_conn() as conn:
            cursor = conn.execute("DELETE FROM rules WHERE rule_id = ?;", (rule_id,))
            conn.commit()
            return cursor.rowcount > 0

    # --- Webhook & Event Ingestion Operations ---
    def record_deleted_comment(self, comment_id: str) -> bool:
        now = time.time()
        with self.get_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO deleted_comments (comment_id, deleted_at) VALUES (?, ?);",
                (comment_id, now)
            )
            # If there's a DM in the queue for this comment that is still queued/pending, cancel it!
            conn.execute(
                "UPDATE dm_queue SET status = 'cancelled', updated_at = ?, last_error = 'comment deleted before sending' WHERE comment_id = ? AND status = 'queued';",
                (now, comment_id)
            )
            conn.commit()
            return True

    def is_comment_deleted(self, comment_id: str) -> bool:
        if not comment_id:
            return False
        with self.get_conn() as conn:
            cursor = conn.execute("SELECT 1 FROM deleted_comments WHERE comment_id = ?;", (comment_id,))
            return cursor.fetchone() is not None

    def process_incoming_event(self, event_data: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        """
        Processes an incoming webhook event atomically:
        Returns (result_status, details)
        result_status:
          - 'duplicate_event': same event_id was already received
          - 'deleted_comment_recorded': comment.deleted processed
          - 'matched': matched rule and enqueued
          - 'user_rule_duplicate': user already received DM for this rule
          - 'no_match': comment didn't match any active rules
          - 'ignored': invalid or unhandled event
        """
        event_id = event_data.get("event_id")
        event_type = event_data.get("event_type")
        sent_at = event_data.get("sent_at")
        data = event_data.get("data", {})
        now = time.time()

        if not event_id:
            return ("ignored", "Missing event_id")

        with self.get_conn() as conn:
            # 1. Check if event_id is duplicate
            try:
                conn.execute(
                    """
                    INSERT INTO webhook_events (event_id, event_type, sent_at, comment_id, user_id, username, text, post_id, raw_json, received_at, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        event_id,
                        event_type or "",
                        sent_at,
                        data.get("comment_id"),
                        data.get("from", {}).get("user_id") if isinstance(data.get("from"), dict) else None,
                        data.get("from", {}).get("username") if isinstance(data.get("from"), dict) else None,
                        data.get("text"),
                        data.get("post_id"),
                        json.dumps(event_data),
                        now,
                        "processing"
                    )
                )
            except sqlite3.IntegrityError:
                # Duplicate event_id received!
                conn.execute(
                    "UPDATE stats_counters SET metric_value = metric_value + 1 WHERE metric_key = 'duplicates_blocked';"
                )
                conn.commit()
                return ("duplicate_event", f"Duplicate event_id {event_id} blocked")

            # 2. Handle comment.deleted event
            if event_type == "comment.deleted":
                comment_id = data.get("comment_id")
                if comment_id:
                    conn.execute(
                        "INSERT OR IGNORE INTO deleted_comments (comment_id, deleted_at) VALUES (?, ?);",
                        (comment_id, now)
                    )
                    conn.execute(
                        "UPDATE dm_queue SET status = 'cancelled', updated_at = ?, last_error = 'comment deleted before sending' WHERE comment_id = ? AND status = 'queued';",
                        (now, comment_id)
                    )
                conn.execute("UPDATE webhook_events SET status = 'deleted_processed' WHERE event_id = ?;", (event_id,))
                conn.commit()
                return ("deleted_comment_recorded", f"Comment {comment_id} deletion recorded")

            # 3. Handle comment.created event
            if event_type == "comment.created":
                comment_id = data.get("comment_id")
                comment_text = data.get("text", "")
                from_obj = data.get("from", {}) or {}
                user_id = from_obj.get("user_id")

                if not user_id:
                    conn.execute("UPDATE webhook_events SET status = 'missing_user_id' WHERE event_id = ?;", (event_id,))
                    conn.commit()
                    return ("ignored", "Missing user_id in comment")

                # Check if this comment_id was already marked deleted (out of order arrival)
                cursor = conn.execute("SELECT 1 FROM deleted_comments WHERE comment_id = ?;", (comment_id,))
                if cursor.fetchone():
                    conn.execute("UPDATE webhook_events SET status = 'comment_already_deleted' WHERE event_id = ?;", (event_id,))
                    conn.commit()
                    return ("ignored", "Comment was already marked as deleted")

                # Find matching rules (case-insensitive substring match)
                cursor = conn.execute("SELECT rule_id, keyword, dm_message FROM rules ORDER BY created_at ASC;")
                rules = cursor.fetchall()
                
                matched_rule = None
                comment_lower = comment_text.lower()
                for rule in rules:
                    if rule["keyword"].lower() in comment_lower:
                        matched_rule = rule
                        break

                if not matched_rule:
                    conn.execute("UPDATE webhook_events SET status = 'no_match' WHERE event_id = ?;", (event_id,))
                    conn.commit()
                    return ("no_match", "No matching keyword rule")

                rule_id = matched_rule["rule_id"]
                dm_message = matched_rule["dm_message"]
                queue_id = f"q_{event_id}_{int(now*1000)}"
                idempotency_key = f"idem_{user_id}_{rule_id}"

                # Try to claim delivery for (user_id, rule_id)
                try:
                    conn.execute(
                        """
                        INSERT INTO user_rule_deliveries (user_id, rule_id, first_comment_id, queue_id, status, created_at)
                        VALUES (?, ?, ?, ?, 'queued', ?);
                        """,
                        (user_id, rule_id, comment_id, queue_id, now)
                    )
                except sqlite3.IntegrityError:
                    # User already received/queued a DM for this rule! Block duplicate.
                    conn.execute(
                        "UPDATE stats_counters SET metric_value = metric_value + 1 WHERE metric_key = 'duplicates_blocked';"
                    )
                    conn.execute("UPDATE webhook_events SET status = 'user_rule_duplicate' WHERE event_id = ?;", (event_id,))
                    conn.commit()
                    return ("user_rule_duplicate", f"User {user_id} already received DM for rule {rule_id}")

                # Enqueue the DM in dm_queue
                conn.execute(
                    """
                    INSERT INTO dm_queue (queue_id, recipient_user_id, message, comment_id, rule_id, idempotency_key, status, attempts, max_attempts, next_attempt_at, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?);
                    """,
                    (queue_id, user_id, dm_message, comment_id, rule_id, idempotency_key, settings.MAX_RETRIES, now, now, now)
                )
                conn.execute("UPDATE webhook_events SET status = 'enqueued' WHERE event_id = ?;", (event_id,))
                conn.commit()
                return ("matched", f"DM enqueued for user {user_id} (rule {rule_id})")

            conn.execute("UPDATE webhook_events SET status = 'unhandled_event_type' WHERE event_id = ?;", (event_id,))
            conn.commit()
            return ("ignored", f"Unhandled event type: {event_type}")

    # --- Queue Fetch & Update Operations ---
    def get_pending_dms(self, limit: int = 50) -> List[Dict[str, Any]]:
        now = time.time()
        with self.get_conn() as conn:
            cursor = conn.execute(
                """
                SELECT queue_id, recipient_user_id, message, comment_id, rule_id, idempotency_key, attempts, max_attempts, next_attempt_at, dm_id
                FROM dm_queue
                WHERE status = 'queued' AND next_attempt_at <= ?
                ORDER BY next_attempt_at ASC
                LIMIT ?;
                """,
                (now, limit)
            )
            return [dict(row) for row in cursor.fetchall()]

    def mark_dm_sending(self, queue_id: str) -> bool:
        now = time.time()
        with self.get_conn() as conn:
            cursor = conn.execute(
                "UPDATE dm_queue SET status = 'sending', updated_at = ? WHERE queue_id = ? AND status = 'queued';",
                (now, queue_id)
            )
            conn.commit()
            return cursor.rowcount > 0

    def mark_dm_accepted(self, queue_id: str, dm_id: str):
        now = time.time()
        with self.get_conn() as conn:
            conn.execute(
                """
                UPDATE dm_queue
                SET status = 'polling', dm_id = ?, updated_at = ?, next_poll_at = ?
                WHERE queue_id = ?;
                """,
                (dm_id, now, now + settings.RECONCILE_INTERVAL_SECONDS, queue_id)
            )
            conn.execute(
                "UPDATE user_rule_deliveries SET dm_id = ?, status = 'polling' WHERE queue_id = ?;",
                (dm_id, queue_id)
            )
            conn.commit()

    def mark_dm_retry(self, queue_id: str, error_msg: str, backoff_seconds: float, increment_attempt: bool = True):
        now = time.time()
        with self.get_conn() as conn:
            if increment_attempt:
                cursor = conn.execute("SELECT attempts, max_attempts FROM dm_queue WHERE queue_id = ?;", (queue_id,))
                row = cursor.fetchone()
                if row:
                    new_attempts = row["attempts"] + 1
                    if new_attempts >= row["max_attempts"]:
                        # Exceeded max attempts -> terminal failure
                        conn.execute(
                            """
                            UPDATE dm_queue
                            SET status = 'failed', attempts = ?, last_error = ?, updated_at = ?
                            WHERE queue_id = ?;
                            """,
                            (new_attempts, f"Max retries exceeded: {error_msg}", now, queue_id)
                        )
                        conn.execute(
                            "UPDATE user_rule_deliveries SET status = 'failed' WHERE queue_id = ?;",
                            (queue_id,)
                        )
                        conn.commit()
                        return
                    else:
                        conn.execute(
                            """
                            UPDATE dm_queue
                            SET status = 'queued', attempts = ?, next_attempt_at = ?, last_error = ?, updated_at = ?
                            WHERE queue_id = ?;
                            """,
                            (new_attempts, now + backoff_seconds, error_msg, now, queue_id)
                        )
            else:
                # Retry without incrementing attempt count (e.g. rate limit 429)
                conn.execute(
                    """
                    UPDATE dm_queue
                    SET status = 'queued', next_attempt_at = ?, last_error = ?, updated_at = ?
                    WHERE queue_id = ?;
                    """,
                    (now + backoff_seconds, error_msg, now, queue_id)
                )
            conn.commit()

    def mark_dm_failed(self, queue_id: str, error_msg: str):
        now = time.time()
        with self.get_conn() as conn:
            conn.execute(
                """
                UPDATE dm_queue
                SET status = 'failed', last_error = ?, updated_at = ?
                WHERE queue_id = ?;
                """,
                (error_msg, now, queue_id)
            )
            conn.execute(
                "UPDATE user_rule_deliveries SET status = 'failed' WHERE queue_id = ?;",
                (queue_id,)
            )
            conn.commit()

    def mark_dm_cancelled(self, queue_id: str, reason: str):
        now = time.time()
        with self.get_conn() as conn:
            conn.execute(
                "UPDATE dm_queue SET status = 'cancelled', last_error = ?, updated_at = ? WHERE queue_id = ?;",
                (reason, now, queue_id)
            )
            conn.execute(
                "UPDATE user_rule_deliveries SET status = 'cancelled' WHERE queue_id = ?;",
                (queue_id,)
            )
            conn.commit()

    # --- Polling & Reconciliation Operations ---
    def get_polling_dms(self, limit: int = 50) -> List[Dict[str, Any]]:
        now = time.time()
        with self.get_conn() as conn:
            cursor = conn.execute(
                """
                SELECT queue_id, recipient_user_id, message, comment_id, rule_id, idempotency_key, attempts, max_attempts, dm_id, poll_attempts
                FROM dm_queue
                WHERE status = 'polling' AND dm_id IS NOT NULL AND next_poll_at <= ?
                ORDER BY next_poll_at ASC
                LIMIT ?;
                """,
                (now, limit)
            )
            return [dict(row) for row in cursor.fetchall()]

    def mark_dm_delivered(self, queue_id: str):
        now = time.time()
        with self.get_conn() as conn:
            conn.execute(
                "UPDATE dm_queue SET status = 'delivered', updated_at = ? WHERE queue_id = ?;",
                (now, queue_id)
            )
            conn.execute(
                "UPDATE user_rule_deliveries SET status = 'delivered' WHERE queue_id = ?;",
                (queue_id,)
            )
            conn.commit()

    def schedule_next_poll(self, queue_id: str, delay_seconds: float = 3.0):
        now = time.time()
        with self.get_conn() as conn:
            conn.execute(
                """
                UPDATE dm_queue
                SET poll_attempts = poll_attempts + 1, next_poll_at = ?, updated_at = ?
                WHERE queue_id = ?;
                """,
                (now + delay_seconds, now, queue_id)
            )
            conn.commit()

    def re_enqueue_failed_reconciliation(self, queue_id: str, error_msg: str, backoff_seconds: float = 2.0):
        """
        When GET /v1/dm/{dm_id} returns status: 'failed', re-enqueue for sending!
        """
        now = time.time()
        with self.get_conn() as conn:
            cursor = conn.execute("SELECT attempts, max_attempts FROM dm_queue WHERE queue_id = ?;", (queue_id,))
            row = cursor.fetchone()
            if row:
                new_attempts = row["attempts"] + 1
                if new_attempts >= row["max_attempts"]:
                    conn.execute(
                        "UPDATE dm_queue SET status = 'failed', attempts = ?, last_error = ?, updated_at = ? WHERE queue_id = ?;",
                        (new_attempts, f"Reconciliation reported failure, max attempts reached: {error_msg}", now, queue_id)
                    )
                    conn.execute("UPDATE user_rule_deliveries SET status = 'failed' WHERE queue_id = ?;", (queue_id,))
                else:
                    # Clear dm_id and re-enqueue for fresh send attempt
                    conn.execute(
                        """
                        UPDATE dm_queue
                        SET status = 'queued', attempts = ?, dm_id = NULL, next_attempt_at = ?, last_error = ?, updated_at = ?
                        WHERE queue_id = ?;
                        """,
                        (new_attempts, now + backoff_seconds, f"Reconciliation returned failed: {error_msg}", now, queue_id)
                    )
                    conn.execute("UPDATE user_rule_deliveries SET status = 'queued', dm_id = NULL WHERE queue_id = ?;", (queue_id,))
            conn.commit()

    # --- Live Stats ---
    def get_stats(self) -> Dict[str, int]:
        with self.get_conn() as conn:
            # 1. Sent: confirmed delivered
            cursor = conn.execute("SELECT COUNT(*) FROM dm_queue WHERE status = 'delivered';")
            sent_count = cursor.fetchone()[0]

            # 2. Failed: terminal failed
            cursor = conn.execute("SELECT COUNT(*) FROM dm_queue WHERE status = 'failed';")
            failed_count = cursor.fetchone()[0]

            # 3. Queued: waiting to send, sending, or waiting on polling reconciliation
            cursor = conn.execute("SELECT COUNT(*) FROM dm_queue WHERE status IN ('queued', 'sending', 'polling');")
            queued_count = cursor.fetchone()[0]

            # 4. Duplicates blocked: counter
            cursor = conn.execute("SELECT metric_value FROM stats_counters WHERE metric_key = 'duplicates_blocked';")
            dup_row = cursor.fetchone()
            duplicates_blocked = dup_row[0] if dup_row else 0

            return {
                "sent": int(sent_count),
                "failed": int(failed_count),
                "queued": int(queued_count),
                "duplicates_blocked": int(duplicates_blocked)
            }

    # --- Debug / UI Queries ---
    def get_recent_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self.get_conn() as conn:
            cursor = conn.execute(
                "SELECT event_id, event_type, sent_at, comment_id, user_id, username, text, received_at, status FROM webhook_events ORDER BY received_at DESC LIMIT ?;",
                (limit,)
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_recent_queue(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self.get_conn() as conn:
            cursor = conn.execute(
                "SELECT queue_id, recipient_user_id, message, comment_id, rule_id, status, attempts, last_error, dm_id, created_at, updated_at FROM dm_queue ORDER BY created_at DESC LIMIT ?;",
                (limit,)
            )
            return [dict(row) for row in cursor.fetchall()]

db = Database()
