# LinkPlease — System Failure Modes Analysis (`FAILURES.md`)

This document details the exact conditions, concurrency races, disk synchronization boundaries, and platform quirks under which this system can still lose a DM, send a duplicate, or report an inaccurate number.

---

### 1. The Async In-Flight Crash Window (In-Flight DM Loss / False Inconsistency)
- **Scenario:** The send worker marks a DM as `'sending'`, pops a token from the rate limiter, and fires `POST /v1/dm/send` over the network. Before PseudoGram's HTTP response (`202 Accepted` with `dm_id`) is received and committed to SQLite, the OS process is killed (e.g., SIGKILL, container eviction, or host power failure).
- **Failure Impact:** 
  - On restart, the DM remains stuck in status `'sending'` in SQLite. Because no background recovery mechanism transitions unacknowledged `'sending'` items back to `'queued'` after a crash without risking double-sends, this DM will not be retried.
  - If PseudoGram actually received the DM before the crash, PseudoGram delivered it, but our database recorded it as aborted/in-flight. Thus, `GET /stats` will under-report `sent` by 1 and permanently over-report `queued` by 1.

---

### 2. Multi-Worker SQLite Write Contention Under Severe Bursts (`SQLITE_BUSY` Drops)
- **Scenario:** When 500 webhook events arrive across dozens of concurrent uvicorn threads in < 2 seconds, all threads attempt concurrent write transactions on `linkplease.db` (`INSERT INTO webhook_events`, `INSERT INTO user_rule_deliveries`, `INSERT INTO dm_queue`).
- **Failure Impact:** 
  - Although WAL mode and a 10,000ms `busy_timeout` are configured, SQLite still uses a single-writer lock. If 100+ concurrent requests wait longer than 10 seconds in the lock queue under extreme I/O starvation (e.g., constrained virtualized disk IOPS on free-tier hosting), SQLite throws `sqlite3.OperationalError: database is locked`.
  - When this occurs, the webhook handler fails to persist the event and returns an error. The event is lost unless the caller (PseudoGram) redelivers it later.

---

### 3. Out-of-Order Deletion Race with Microsecond Network Latency
- **Scenario:** A user comments `PRICE` and immediately deletes it. Due to network routing jitter, `comment.deleted` arrives at our server **5ms after** `POST /v1/dm/send` has already been dispatched over HTTP, but **before** `POST /v1/dm/send` completes on the remote server.
- **Failure Impact:**
  - Our deletion handler marks the comment as deleted in `deleted_comments` and queries `dm_queue WHERE status = 'queued'`. However, the DM is already in status `'sending'` (or already in transit on the wire).
  - The DM cannot be intercepted or revoked once the socket write has begun. The user will receive the DM despite deleting their comment prior to delivery.

---

### 4. Downstream Reconciliation Delay & Temporary Count Discrepancies Under Burst Load
- **Scenario:** In a 500-comment simulation, 400 DMs are queued. Because PseudoGram strictly throttles `POST /v1/dm/send` to 10 requests per rolling 60 seconds (with 429 rate limit backoffs), it will take at least 40 minutes to send 400 DMs. Furthermore, roughly 15% of accepted DMs asynchronously transition to `failed` and require re-enqueuing and retries.
- **Failure Impact:**
  - If `GET /stats` is queried during the test run (e.g., at $T=60s$), `GET /stats` will honestly report `sent: 10, queued: 390`. A naive evaluation script expecting instantaneous $T=10s$ final state will see a disparity between total sent and total truth until the rate-limited queue drains and all asynchronous polls complete.

---

### 5. Asynchronous Terminal Polling Timeout (Dangling Accepted DMs)
- **Scenario:** A DM is accepted by `POST /v1/dm/send` (`dm_id: dm_123`) and entered into `'polling'` status. PseudoGram's background worker hangs or experiences an unrecoverable internal database partition where `GET /v1/dm/dm_123` returns `{"status": "queued"}` indefinitely (never transitioning to `delivered` or `failed`).
- **Failure Impact:**
  - After reaching `MAX_POLL_ATTEMPTS` (30 attempts over ~90 seconds), our reconciliation loop stops polling to prevent infinite network spam.
  - The DM remains marked as delivered or stuck in polling status. If PseudoGram eventually drops it server-side without updating the status endpoint, our `sent` metric will over-report by 1 compared to actual creator inbox delivery.

---

### 6. Clock Skew and Exponential Backoff Drift Across Restarts
- **Scenario:** In-flight retries store their next wake-up timestamp as absolute epoch time `next_attempt_at = time.time() + backoff`. If system clock synchronization (NTP) adjusts the host clock backwards by 60 seconds (or VM snapshot resumption occurs), pending retry items in SQLite will wait an additional 60 seconds before being picked up by `get_pending_dms()`.
- **Failure Impact:**
  - DM delivery latency increases temporarily during NTP step-adjustments.
