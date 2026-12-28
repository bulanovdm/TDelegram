"""Structured errors for TDelegram with flood handling."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Any


class TelegramError(Exception):
    """Base error for a TDLib `error` object."""

    def __init__(self, code: int, message: str, method: str = "") -> None:
        super().__init__(f"TDLib error {code} in {method or 'request'}: {message}")
        self.code = code
        self.message = message
        self.method = method


class AuthError(TelegramError):
    """Authentication / authorization failures (401)."""


class TelegramPermissionError(TelegramError):
    """Forbidden / missing rights (403)."""


class NotFoundError(TelegramError):
    """Requested object does not exist (404)."""


class InvalidRequest(TelegramError):
    """Bad request arguments (400 and friends)."""


class FloodWait(TelegramError):
    """Rate limited. `retry_after` is seconds to wait."""

    def __init__(self, code: int, message: str, method: str, retry_after: int) -> None:
        super().__init__(code, message, method)
        self.retry_after = retry_after


class TransportError(TelegramError):
    """Local transport failure (no TDLib error code)."""

    def __init__(self, message: str) -> None:
        super().__init__(-1, message, "transport")


class TelegramTimeoutError(TransportError):
    """Timed out waiting for a TDLib response."""


class ConfirmationRequired(TelegramError):
    """A mutating call was attempted without confirmation."""

    def __init__(self, method: str, verdict: str, preview: dict[str, Any]) -> None:
        super().__init__(0, f"{verdict} operation {method} requires confirmation", method)
        self.verdict = verdict
        self.preview = preview


class WriteConfirmationRequired(ConfirmationRequired):
    def __init__(self, method: str, preview: dict[str, Any]) -> None:
        super().__init__(method, "write", preview)


class DestructiveConfirmationRequired(ConfirmationRequired):
    def __init__(self, method: str, preview: dict[str, Any]) -> None:
        super().__init__(method, "destructive", preview)


_RETRY_PATTERNS = (
    re.compile(r"(?:flood|slowmode)[_\s]+wait[_\s]+(\d+(?:\.\d+)?)", re.IGNORECASE),
    re.compile(r"retry[_\s]+after[_\s]*(\d+(?:\.\d+)?)", re.IGNORECASE),
    re.compile(r"wait[_\s]+(\d+(?:\.\d+)?)", re.IGNORECASE),
)


def parse_retry_after(message: str) -> int:
    """Extract retry seconds from a FLOOD_WAIT / SLOWMODE_WAIT message.

    Telegram writes the wait in several shapes -- `FLOOD_WAIT_27`,
    `SLOWMODE_WAIT_12`, `retry_after 9`, `retry after 5`, `wait 2.5` -- and
    the underscore forms used to parse as zero, so the retry policy fell
    back to a short exponential delay and retried far earlier than told.
    Fractional waits round up: retrying early is what gets an account
    rate-limited harder.
    """
    for pattern in _RETRY_PATTERNS:
        match = pattern.search(message)
        if match:
            return math.ceil(float(match.group(1)))
    return 0


def from_td_error(obj: dict[str, Any], method: str = "") -> TelegramError:
    """Map a TDLib `error` object to the exception hierarchy."""
    code = int(obj.get("code", 0))
    if code == 406:
        # TDLib's scheme is explicit: a 406 error message "must not be
        # processed in any way and must not be displayed to the user". Keep
        # the code, drop the server text entirely -- including from the
        # flood check below, which a stray "retry after" in a 406 message
        # used to turn into a retryable FloodWait.
        return TelegramError(406, "", method)
    message = str(obj.get("message", "unknown error"))
    lowered = message.lower()
    if "flood" in lowered or code == 429 or "slowmode" in lowered or "retry after" in lowered:
        return FloodWait(code, message, method, parse_retry_after(message))
    if code == 401:
        return AuthError(code, message, method)
    if code == 403:
        return TelegramPermissionError(code, message, method)
    if code == 404:
        return NotFoundError(code, message, method)
    if code == 400:
        return InvalidRequest(code, message, method)
    if code == 420:
        return FloodWait(code, message, method, parse_retry_after(message))
    if code == 429:
        return FloodWait(code, message, method, parse_retry_after(message))
    return TelegramError(code, message, method)


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retry for reads. Writes never auto-retry on FloodWait."""

    max_attempts: int = 4
    max_total_wait: float = 60.0
    base_delay: float = 1.0

    def delay_for(self, attempt: int, retry_after: int) -> float:
        # Check the uncapped delay against the remaining budget before sleeping.
        return float(retry_after) if retry_after > 0 else self.base_delay * (2.0**attempt)


def should_retry_read(
    error: TelegramError,
    attempt: int,
    policy: RetryPolicy,
    waited: float = 0.0,
    delay: float = 0.0,
) -> bool:
    """Whether a FloodWait on a read may be slept through and retried.

    Bounded by attempts and by the cumulative `max_total_wait` budget: the
    server's own hinted delay counts against the budget, so a hint larger
    than what is left raises instead of sleeping past it.
    """
    return (
        isinstance(error, FloodWait)
        and attempt < policy.max_attempts
        and waited + delay <= policy.max_total_wait
    )


def sleep_retry(delay: float) -> None:
    time.sleep(delay)
