"""Slack-compatible incoming-webhook notifications with retries and backoff."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)


@dataclass
class NotifyResult:
    ok: bool
    attempts: int
    detail: str


def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SlackNotifier:
    """POSTs ``{"text": ...}`` to a Slack-style incoming webhook.

    Retries network errors, 429 and 5xx with capped exponential backoff and full
    jitter, and honours ``Retry-After`` (also capped). Other 4xx responses mean the
    request itself is wrong, so they fail immediately instead of retrying.
    """

    def __init__(
        self,
        url: str | None,
        *,
        max_attempts: int = 5,
        backoff_base: float = 0.5,
        backoff_max: float = 8.0,
        timeout: float = 5.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.url = url
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self.timeout = timeout
        self._transport = transport
        self._sleep = sleep
        self._rng = rng or random.Random()  # noqa: S311 - jitter, not crypto

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        if retry_after is not None:
            try:
                return min(max(float(retry_after), 0.0), self.backoff_max)
            except ValueError:
                pass
        ceiling = min(self.backoff_max, self.backoff_base * (2 ** (attempt - 1)))
        return self._rng.uniform(0, ceiling)

    def send(self, text: str) -> NotifyResult:
        if not self.url:
            return NotifyResult(False, 0, "no webhook URL configured")
        detail = ""
        with httpx.Client(timeout=self.timeout, transport=self._transport) as client:
            for attempt in range(1, self.max_attempts + 1):
                retry_after: str | None = None
                try:
                    response = client.post(self.url, json={"text": text})
                except httpx.HTTPError as exc:
                    detail = f"{type(exc).__name__}"
                else:
                    if response.is_success:
                        return NotifyResult(True, attempt, f"HTTP {response.status_code}")
                    detail = f"HTTP {response.status_code}"
                    if response.status_code != 429 and response.status_code < 500:
                        return NotifyResult(False, attempt, detail)
                    retry_after = response.headers.get("Retry-After")
                if attempt < self.max_attempts:
                    delay = self._backoff(attempt, retry_after)
                    log.warning(
                        "notification attempt %d failed (%s), retrying in %.2fs",
                        attempt,
                        detail,
                        delay,
                    )
                    self._sleep(delay)
        return NotifyResult(False, self.max_attempts, f"gave up: {detail}")
