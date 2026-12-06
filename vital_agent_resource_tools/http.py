"""What every outside-service client in the library shares (planning_chat.ai 20 §2a.2, §2a.3 in vital-collab).

- ``Cost``: what a call cost, as the provider counts it (provider, SKU, units). Prices live with the caller
  (vital_agent_common.pricing), so a price change never needs a library release.
- ``Breaker``: a circuit breaker per provider: after ``failures`` failures within ``window_s`` it opens for ``open_s``,
  so turns don't each wait for a provider that's down. In memory, per process (a warm Lambda keeps it).
- ``request``: one HTTP call with its own timeout, one retry on a timeout, a connection error or a 5xx, and the
  breaker. A 4xx isn't retried and doesn't count against the provider (it's the request's fault).

Nothing here logs a query, a place, a prompt or a result: only the provider, the status and the time.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from typing import Any, Callable, Optional

import httpx
from pydantic import BaseModel

logger = logging.getLogger(__name__)


class Cost(BaseModel):
    provider: str
    sku: str
    units: int = 1


class ProviderError(Exception):
    """A provider call that failed. ``status``: the HTTP status, if there was one; ``retryable``: worth another try
    later (timeouts, 5xx, 429, an open breaker)."""

    def __init__(self, message: str, status: Optional[int] = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class Breaker:
    def __init__(self, failures: int = 3, window_s: float = 60.0, open_s: float = 300.0,
                 clock: Callable[[], float] = time.monotonic):
        self.failures, self.window_s, self.open_s, self.clock = failures, window_s, open_s, clock
        self._recent: deque[float] = deque()
        self._open_until = 0.0

    def allow(self) -> bool:
        return self.clock() >= self._open_until

    def record(self, ok: bool) -> None:
        now = self.clock()
        if ok:
            self._recent.clear()
            return
        self._recent.append(now)
        while self._recent and now - self._recent[0] > self.window_s:
            self._recent.popleft()
        if len(self._recent) >= self.failures:
            self._open_until = now + self.open_s
            self._recent.clear()


async def request(client: httpx.AsyncClient, method: str, url: str, *, provider: str, timeout: float,
                  breaker: Optional[Breaker] = None, retries: int = 1, **kwargs: Any) -> httpx.Response:
    """The response of a successful (2xx) call. Raises ProviderError otherwise."""
    if breaker is not None and not breaker.allow():
        raise ProviderError(f"{provider} is unavailable for now", retryable=True)
    last: Optional[ProviderError] = None
    for attempt in range(retries + 1):
        t0 = time.monotonic()
        try:
            resp = await client.request(method, url, timeout=timeout, **kwargs)
        except httpx.TimeoutException:
            last = ProviderError(f"{provider} timed out", retryable=True)
        except httpx.TransportError as e:
            last = ProviderError(f"{provider} could not be reached ({type(e).__name__})", retryable=True)
        else:
            ms = int((time.monotonic() - t0) * 1000)
            logger.info(f"provider_call provider={provider} status={resp.status_code} ms={ms} attempt={attempt + 1}")
            if resp.is_success:
                if breaker is not None:
                    breaker.record(True)
                return resp
            if resp.status_code == 429:
                last = ProviderError(f"{provider} is rate limiting", status=429, retryable=True)
                break                                       # retrying at once only adds to it
            if resp.status_code < 500:
                if breaker is not None:
                    breaker.record(True)                    # the provider answered: our request was wrong
                raise ProviderError(f"{provider} refused the request ({resp.status_code})", status=resp.status_code)
            last = ProviderError(f"{provider} failed ({resp.status_code})", status=resp.status_code, retryable=True)
    if breaker is not None:
        breaker.record(False)
    assert last is not None
    raise last


def make_client(client: Optional[httpx.AsyncClient]) -> httpx.AsyncClient:
    """The caller's client, or one for this provider object (kept for its lifetime: a warm Lambda reuses it)."""
    return client if client is not None else httpx.AsyncClient(follow_redirects=False)
