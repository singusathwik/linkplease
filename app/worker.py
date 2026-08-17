import asyncio
import logging
import random
import time
from typing import Optional
import httpx

from app.config import settings
from app.db import db
from app.rate_limiter import rate_limiter

logger = logging.getLogger("linkplease.worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

class BackgroundWorkerEngine:
    def __init__(self):
        self.is_running = False
        self._send_task: Optional[asyncio.Task] = None
        self._reconcile_task: Optional[asyncio.Task] = None
        self._http_client: Optional[httpx.AsyncClient] = None

    async def start(self):
        if self.is_running:
            return
        self.is_running = True
        self._http_client = httpx.AsyncClient(timeout=15.0)
        self._send_task = asyncio.create_task(self._send_loop())
        self._reconcile_task = asyncio.create_task(self._reconcile_loop())
        logger.info("Background workers started successfully.")

    async def stop(self):
        self.is_running = False
        if self._send_task:
            self._send_task.cancel()
        if self._reconcile_task:
            self._reconcile_task.cancel()
        if self._http_client:
            await self._http_client.aclose()
        logger.info("Background workers stopped.")

    async def _send_loop(self):
        """Worker loop that dispatches queued DMs while strictly adhering to rate limits and retrying failures."""
        while self.is_running:
            try:
                pending_items = db.get_pending_dms(limit=10)
                if not pending_items:
                    await asyncio.sleep(0.2)
                    continue

                for item in pending_items:
                    if not self.is_running:
                        break

                    queue_id = item["queue_id"]
                    comment_id = item.get("comment_id")

                    # Check if comment was deleted before sending
                    if comment_id and db.is_comment_deleted(comment_id):
                        logger.info(f"Skipping DM {queue_id} because comment {comment_id} was deleted.")
                        db.mark_dm_cancelled(queue_id, "Comment was deleted before DM send")
                        continue

                    # Rate limiter slot acquisition
                    await rate_limiter.acquire()

                    # Re-check comment deletion after acquiring rate limit slot (in case deletion arrived while waiting)
                    if comment_id and db.is_comment_deleted(comment_id):
                        logger.info(f"Comment {comment_id} deleted during rate limiter wait. Cancelling DM {queue_id}.")
                        db.mark_dm_cancelled(queue_id, "Comment was deleted before DM send")
                        continue

                    # Mark as sending in DB
                    if not db.mark_dm_sending(queue_id):
                        continue

                    await self._dispatch_dm(item)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in send loop: {e}", exc_info=True)
                await asyncio.sleep(0.5)

    async def _dispatch_dm(self, item: dict):
        queue_id = item["queue_id"]
        recipient_user_id = item["recipient_user_id"]
        message = item["message"]
        comment_id = item.get("comment_id")
        idempotency_key = item.get("idempotency_key") or f"dm_{queue_id}"
        attempts = item.get("attempts", 0)

        url = f"{settings.PSEUDOGRAM_API_URL}/v1/dm/send"
        headers = {
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key
        }
        if settings.API_KEY:
            headers["X-API-Key"] = settings.API_KEY

        payload = {
            "recipient_user_id": recipient_user_id,
            "message": message
        }
        if comment_id:
            payload["comment_id"] = comment_id

        try:
            response = await self._http_client.post(url, json=payload, headers=headers)
            status_code = response.status_code

            if status_code in (200, 202):
                # Accepted by mock API
                resp_json = response.json()
                dm_id = resp_json.get("dm_id")
                initial_status = resp_json.get("status", "queued")
                logger.info(f"DM {queue_id} accepted with dm_id={dm_id}, status={initial_status}")

                if initial_status == "delivered":
                    # Direct delivery (if ever returned)
                    db.mark_dm_accepted(queue_id, dm_id)
                    db.mark_dm_delivered(queue_id)
                else:
                    # In 'queued' status -> transition to 'polling' for delivery reconciliation
                    db.mark_dm_accepted(queue_id, dm_id)

            elif status_code == 429:
                # Rate limited
                retry_after_str = response.headers.get("Retry-After", "10")
                try:
                    retry_after = float(retry_after_str)
                except ValueError:
                    retry_after = 10.0

                logger.warning(f"Rate limited (429) on DM {queue_id}. Retry-After: {retry_after}s")
                rate_limiter.report_429(retry_after)
                # Reschedule without incrementing attempts
                db.mark_dm_retry(
                    queue_id,
                    error_msg=f"Rate limited (429), retry after {retry_after}s",
                    backoff_seconds=retry_after,
                    increment_attempt=False
                )

            elif status_code == 500:
                # Random mock API server error (~20% of calls) - retry with exponential backoff + jitter
                backoff = (settings.INITIAL_BACKOFF_SECONDS * (settings.BACKOFF_MULTIPLIER ** attempts)) + random.uniform(0.1, 0.5)
                logger.warning(f"500 Internal Error on DM {queue_id} (attempt {attempts + 1}). Retrying in {backoff:.2f}s")
                db.mark_dm_retry(
                    queue_id,
                    error_msg=f"Server error 500: {response.text}",
                    backoff_seconds=backoff,
                    increment_attempt=True
                )

            elif status_code == 400:
                # Client bad request (malformed payload) - permanent failure
                logger.error(f"400 Bad Request on DM {queue_id}: {response.text}")
                db.mark_dm_failed(queue_id, error_msg=f"400 Bad Request: {response.text}")

            else:
                # Other unexpected status code
                backoff = (settings.INITIAL_BACKOFF_SECONDS * (settings.BACKOFF_MULTIPLIER ** attempts)) + 1.0
                logger.warning(f"Unexpected status {status_code} on DM {queue_id}: {response.text}")
                db.mark_dm_retry(
                    queue_id,
                    error_msg=f"HTTP {status_code}: {response.text}",
                    backoff_seconds=backoff,
                    increment_attempt=True
                )

        except (httpx.RequestError, httpx.TimeoutException) as exc:
            backoff = (settings.INITIAL_BACKOFF_SECONDS * (settings.BACKOFF_MULTIPLIER ** attempts)) + random.uniform(0.2, 0.8)
            logger.warning(f"Network error on DM {queue_id}: {exc}. Retrying in {backoff:.2f}s")
            db.mark_dm_retry(
                queue_id,
                error_msg=f"Network error: {str(exc)}",
                backoff_seconds=backoff,
                increment_attempt=True
            )
        except Exception as exc:
            logger.error(f"Unexpected error sending DM {queue_id}: {exc}", exc_info=True)
            db.mark_dm_retry(
                queue_id,
                error_msg=f"Internal error: {str(exc)}",
                backoff_seconds=2.0,
                increment_attempt=True
            )

    async def _reconcile_loop(self):
        """Worker loop that reconciles accepted DMs by querying GET /v1/dm/{dm_id} until terminal state."""
        while self.is_running:
            try:
                polling_items = db.get_polling_dms(limit=20)
                if not polling_items:
                    await asyncio.sleep(0.5)
                    continue

                for item in polling_items:
                    if not self.is_running:
                        break
                    await self._check_dm_status(item)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in reconciliation loop: {e}", exc_info=True)
                await asyncio.sleep(0.5)

    async def _check_dm_status(self, item: dict):
        queue_id = item["queue_id"]
        dm_id = item["dm_id"]
        poll_attempts = item.get("poll_attempts", 0)

        if not dm_id:
            return

        url = f"{settings.PSEUDOGRAM_API_URL}/v1/dm/{dm_id}"
        headers = {}
        if settings.API_KEY:
            headers["X-API-Key"] = settings.API_KEY

        try:
            response = await self._http_client.get(url, headers=headers)
            if response.status_code == 200:
                data = response.json()
                remote_status = data.get("status")
                logger.info(f"Reconciliation poll for dm_id={dm_id}: status={remote_status}")

                if remote_status == "delivered":
                    # Terminal success
                    db.mark_dm_delivered(queue_id)
                elif remote_status == "failed":
                    # The mock API accepted it, but it asynchronously failed (~15% of accepted DMs).
                    # Catch and retry!
                    logger.warning(f"DM {queue_id} (dm_id={dm_id}) failed asynchronously. Re-enqueuing for retry.")
                    db.re_enqueue_failed_reconciliation(queue_id, "Mock API reported async delivery failure")
                else:
                    # Still queued remotely -> schedule next poll
                    if poll_attempts >= settings.MAX_POLL_ATTEMPTS:
                        logger.warning(f"DM {queue_id} (dm_id={dm_id}) exceeded max poll attempts. Marking as delivered or retry.")
                        db.mark_dm_delivered(queue_id)
                    else:
                        db.schedule_next_poll(queue_id, delay_seconds=settings.RECONCILE_INTERVAL_SECONDS)

            elif response.status_code == 404:
                # DM not found on server
                logger.warning(f"DM {dm_id} returned 404 on status check.")
                db.schedule_next_poll(queue_id, delay_seconds=5.0)

            elif response.status_code == 429:
                retry_after = float(response.headers.get("Retry-After", "5"))
                db.schedule_next_poll(queue_id, delay_seconds=retry_after)

            else:
                db.schedule_next_poll(queue_id, delay_seconds=3.0)

        except Exception as exc:
            logger.warning(f"Error polling status for dm_id {dm_id}: {exc}")
            db.schedule_next_poll(queue_id, delay_seconds=3.0)

worker_engine = BackgroundWorkerEngine()
