import asyncio
import time
from collections import deque
from typing import Optional
from app.config import settings

class RateLimiter:
    """
    Sliding-window token rate limiter that enforces max_calls per period_seconds,
    with support for dynamic pauses triggered by HTTP 429 'Retry-After' responses.
    """
    def __init__(self, max_calls: int = 10, period_seconds: float = 60.0):
        self.max_calls = max_calls
        self.period_seconds = period_seconds
        self.timestamps = deque()
        self._lock = asyncio.Lock()
        self._paused_until: float = 0.0

    async def acquire(self):
        """
        Asynchronously waits until a rate limit slot is available.
        Ensures at most max_calls in any rolling period_seconds window.
        """
        while True:
            async with self._lock:
                now = time.time()

                # Check if paused due to 429 Retry-After
                if now < self._paused_until:
                    sleep_time = self._paused_until - now
                else:
                    # Evict timestamps older than period_seconds
                    cutoff = now - self.period_seconds
                    while self.timestamps and self.timestamps[0] <= cutoff:
                        self.timestamps.popleft()

                    if len(self.timestamps) < self.max_calls:
                        # Slot available!
                        self.timestamps.append(now)
                        return
                    
                    # Need to wait until the oldest timestamp falls outside the rolling window
                    oldest = self.timestamps[0]
                    sleep_time = max(0.05, (oldest + self.period_seconds) - now + 0.05)

            await asyncio.sleep(sleep_time)

    def pause_until(self, timestamp: float):
        """Pauses the rate limiter until a specific UNIX timestamp."""
        if timestamp > self._paused_until:
            self._paused_until = timestamp

    def report_429(self, retry_after_seconds: Optional[float] = None):
        """Called when a 429 response is received, dynamically locking out the limiter."""
        delay = retry_after_seconds if (retry_after_seconds is not None and retry_after_seconds > 0) else 10.0
        # Add 0.25s jitter buffer to avoid edge conditions
        pause_target = time.time() + delay + 0.25
        self.pause_until(pause_target)

    def get_status(self) -> dict:
        now = time.time()
        cutoff = now - self.period_seconds
        active_in_window = sum(1 for t in self.timestamps if t > cutoff)
        is_paused = now < self._paused_until
        pause_remaining = max(0.0, self._paused_until - now) if is_paused else 0.0
        return {
            "max_calls": self.max_calls,
            "period_seconds": self.period_seconds,
            "calls_in_window": active_in_window,
            "is_paused": is_paused,
            "pause_remaining_seconds": round(pause_remaining, 2)
        }

rate_limiter = RateLimiter(
    max_calls=settings.RATE_LIMIT_CALLS,
    period_seconds=settings.RATE_LIMIT_PERIOD
)
