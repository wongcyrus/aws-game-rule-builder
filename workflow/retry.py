"""Transient Bedrock / ConverseStream retry helpers for resilient agent calls."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import time
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

TRANSIENT_BEDROCK_ERROR_TOKENS: tuple[str, ...] = (
    "EventStreamError",
    "internalServerException",
    "InternalServerException",
    "ServiceUnavailableException",
    "serviceUnavailableException",
    "ThrottlingException",
    "throttlingException",
    "TooManyRequestsException",
    "ModelTimeoutException",
    "modelTimeoutException",
    "ModelNotReadyException",
    "ReadTimeoutError",
    "EndpointConnectionError",
    "ConnectionClosedError",
)

_NON_RETRYABLE_CLASS_NAMES = frozenset(
    {"BudgetExceededError", "SessionExpiredError", "WorkflowStopRequested"}
)
_NON_RETRYABLE_TOKENS: tuple[str, ...] = (
    "AccessDeniedException",
    "ValidationException",
)


def _iter_exception_chain(exc: BaseException):
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def is_transient_bedrock_error(exc: BaseException) -> bool:
    """Return True when ``exc`` (or its cause chain) is a transient Bedrock stream/API fault."""
    chain = list(_iter_exception_chain(exc))
    for item in chain:
        if isinstance(item, (KeyboardInterrupt, SystemExit)):
            return False
        cls_name = type(item).__name__
        if cls_name in _NON_RETRYABLE_CLASS_NAMES:
            return False
        msg = str(item)
        err_code = ""
        response = getattr(item, "response", None)
        if isinstance(response, dict):
            err_code = str((response.get("Error") or {}).get("Code") or "")
        combined = f"{cls_name} {err_code} {msg}"
        if any(tok in combined for tok in _NON_RETRYABLE_TOKENS):
            return False

    for item in chain:
        cls_name = type(item).__name__
        err_code = ""
        response = getattr(item, "response", None)
        if isinstance(response, dict):
            err_code = str((response.get("Error") or {}).get("Code") or "")
        combined = f"{cls_name} {err_code} {item}"
        if any(tok in combined for tok in TRANSIENT_BEDROCK_ERROR_TOKENS):
            return True
    return False


def call_with_transient_bedrock_retry(
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay_seconds: float = 3.0,
    on_retry: Callable[[int, BaseException], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    label: str = "bedrock_call",
) -> T:
    """Execute ``fn()`` with exponential backoff on transient Bedrock failures."""
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except BaseException as exc:
            if attempt >= attempts or not is_transient_bedrock_error(exc):
                raise
            delay = base_delay_seconds * (2 ** (attempt - 1))
            logger.warning(
                "%s hit transient Bedrock error (%s); retrying %d/%d in %.1fs",
                label,
                exc,
                attempt + 1,
                attempts,
                delay,
            )
            if on_retry is not None:
                on_retry(attempt, exc)
            if delay > 0:
                sleep_fn(delay)
    raise AssertionError("Unreachable retry loop termination")


async def async_call_with_transient_bedrock_retry(
    fn: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = 3,
    base_delay_seconds: float = 3.0,
    on_retry: Callable[[int, BaseException], None] | None = None,
    sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    label: str = "bedrock_async_call",
) -> T:
    """Execute awaitable ``fn()`` with exponential backoff on transient Bedrock failures."""
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        try:
            return await fn()
        except BaseException as exc:
            if attempt >= attempts or not is_transient_bedrock_error(exc):
                raise
            delay = base_delay_seconds * (2 ** (attempt - 1))
            logger.warning(
                "%s hit transient Bedrock error (%s); retrying %d/%d in %.1fs",
                label,
                exc,
                attempt + 1,
                attempts,
                delay,
            )
            if on_retry is not None:
                on_retry(attempt, exc)
            if delay > 0:
                await sleep_fn(delay)
    raise AssertionError("Unreachable async retry loop termination")
