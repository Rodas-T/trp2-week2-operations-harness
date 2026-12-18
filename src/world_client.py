"""Synchronous adapter around the world's MCP Streamable HTTP service."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import re
import threading
import time
from datetime import timedelta
from typing import Any, Callable, Optional

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

RETRYABLE_CODES = {
    "unavailable",
    "overloaded",
    "rate_limited",
    "internal",
    "service_unavailable",
    "timeout",
    "try_again",
    "busy",
    "transport_error",
    "429",
    "502",
    "503",
    "504",
}

# Bounded backoff shared by all retries. Tests may patch this to (0, ...).
DEFAULT_RETRY_DELAYS = (0.25, 0.5, 1.0, 2.0)


class WorldToolError(Exception):
    """An error reported by the world service or its transport."""

    def __init__(self, message: str, code: Optional[str] = None, *, retryable: Optional[bool] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        if retryable is None:
            retryable = bool(code and str(code).lower() in RETRYABLE_CODES)
        self.retryable = bool(retryable)


def is_retryable_error(exc: BaseException) -> bool:
    if isinstance(exc, WorldToolError):
        if exc.code and str(exc.code).lower() in RETRYABLE_CODES:
            return True
        return bool(getattr(exc, "retryable", False))
    # httpx / anyio transport failures are treated as transient.
    return True


def _extract_error(result) -> WorldToolError:
    pieces = []
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if text:
            pieces.append(text)
    raw = "\n".join(pieces).strip()
    code = None
    message = raw or "World service returned an error."
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                error = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
                code = error.get("code") or error.get("type")
                message = error.get("message") or message
                if error.get("retryable") is True:
                    return WorldToolError(str(message), str(code) if code else None, retryable=True)
        except (ValueError, TypeError):
            pass
    return WorldToolError(str(message), str(code) if code else None)


def _parse_result(result) -> Any:
    if getattr(result, "isError", False):
        raise _extract_error(result)
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return structured
    pieces = []
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if text is not None:
            pieces.append(text)
    if not pieces:
        return {}
    joined = "\n".join(pieces)
    try:
        return json.loads(joined)
    except (ValueError, TypeError):
        return {"text": joined}


async def _call_tool_async(
    mcp_url: str,
    token: str,
    name: str,
    arguments: dict,
    timeout: float,
) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    async with streamablehttp_client(mcp_url, headers=headers, timeout=timeout) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(name, arguments or {}, read_timeout_seconds=timedelta(seconds=timeout))
            return _parse_result(result)


_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[^\s,'\"]+", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(r"(Authorization\s*[:=]\s*)[^\r\n]+", re.IGNORECASE)


def _sanitize_exception_message(exc: BaseException, mcp_url: str, token: str) -> str:
    """Keep diagnostic text while removing transport secrets and arguments."""
    message = str(exc)
    if mcp_url:
        message = message.replace(mcp_url, "[redacted-url]")
    if token:
        message = message.replace(token, "[redacted-token]")
    message = _URL_RE.sub("[redacted-url]", message)
    message = _BEARER_RE.sub(r"\1[redacted-token]", message)
    message = _AUTH_HEADER_RE.sub(r"\1[redacted-token]", message)
    return message.strip()


def sanitize_text(text: Any) -> str:
    """Remove URLs, bearer tokens and auth headers from diagnostic text."""
    message = str(text or "")
    message = _URL_RE.sub("[redacted-url]", message)
    message = _BEARER_RE.sub(r"\1[redacted-token]", message)
    message = _AUTH_HEADER_RE.sub(r"\1[redacted-token]", message)
    message = re.sub(r"(?i)((?:factory|app|relay)[_-]?token\s*[:=]\s*)[^\s,;]+", r"\1[redacted-token]", message)
    message = re.sub(r"whsec_[A-Za-z0-9+/=_-]+", "whsec_[redacted]", message)
    return message.strip()


def _exception_diagnostic(exc: BaseException, mcp_url: str, token: str) -> str:
    """Describe an exception and recurse into BaseExceptionGroup members."""
    label = type(exc).__name__
    message = _sanitize_exception_message(exc, mcp_url, token)
    parts = [f"{label}: {message}" if message else label]
    if isinstance(exc, BaseExceptionGroup):
        for nested in exc.exceptions:
            parts.append(_exception_diagnostic(nested, mcp_url, token))
    return "; ".join(parts)


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Called from inside an event loop: run on a private loop in a worker thread.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class McpWorldClient:
    """MCP client bound to one run's world URL and token.

    Each call opens a short Streamable HTTP session. That keeps calls usable from
    worker threads and avoids sharing a session across concurrent deliveries.
    """

    def __init__(self, mcp_url: str, token: str, *, timeout: float = 20.0):
        if not mcp_url:
            raise ValueError("World mcp_url is missing.")
        if not token:
            raise ValueError("World token is missing.")
        self.mcp_url = mcp_url
        self._token = token
        self.timeout = timeout

    def call_tool(self, name: str, arguments: Optional[dict] = None, *, timeout: Optional[float] = None) -> Any:
        call_timeout = float(timeout or self.timeout)
        try:
            return _run_async(
                asyncio.wait_for(
                    _call_tool_async(self.mcp_url, self._token, name, arguments or {}, call_timeout),
                    timeout=call_timeout + 2.0,
                )
            )
        except WorldToolError:
            raise
        except Exception as exc:  # transport / timeout / protocol errors
            detail = _exception_diagnostic(exc, self.mcp_url, self._token)
            raise WorldToolError(f"{name} transport failed: {detail}", "transport_error") from exc

    def __repr__(self) -> str:
        return f"McpWorldClient({self.mcp_url!r})"


def default_client_factory(world: dict, token_kind: str):
    if not isinstance(world, dict):
        raise ValueError("World connection details are missing.")
    token_key = "factory_token" if token_kind == "factory" else "app_token"
    return McpWorldClient(world.get("mcp_url", ""), world.get(token_key, ""))


def call_with_retry(
    client,
    name: str,
    arguments: Optional[dict] = None,
    *,
    attempts: Optional[int] = None,
    delays: Optional[tuple] = None,
    sleep: Callable[[float], None] = time.sleep,
    timeout: Optional[float] = None,
    on_attempt: Optional[Callable[[int, Optional[BaseException]], None]] = None,
) -> Any:
    """Call a world tool with bounded retry for transient failures.

    Non-idempotent callers must build the same ``idempotency_key`` into
    ``arguments`` so every retry repeats the same logical operation.  The
    optional ``on_attempt(attempt_number, error)`` callback receives one
    notification per attempt (``error is None`` on success) so callers can
    persist sanitized attempt records without recording arguments.
    """
    delay_list = DEFAULT_RETRY_DELAYS if delays is None else delays
    max_attempts = attempts if attempts is not None else len(delay_list) + 1
    max_attempts = max(1, min(int(max_attempts), 10))

    def _notify(attempt_number: int, error: Optional[BaseException]) -> None:
        if on_attempt is None:
            return
        try:
            on_attempt(attempt_number, error)
        except Exception:
            pass

    last_error = None
    for attempt in range(max_attempts):
        try:
            if timeout is not None:
                try:
                    result = client.call_tool(name, arguments or {}, timeout=timeout)
                except TypeError:
                    result = client.call_tool(name, arguments or {})
            else:
                result = client.call_tool(name, arguments or {})
            _notify(attempt + 1, None)
            return result
        except WorldToolError as exc:
            last_error = exc
            _notify(attempt + 1, exc)
            if not is_retryable_error(exc) or attempt >= max_attempts - 1:
                raise
            sleep(delay_list[min(attempt, len(delay_list) - 1)])
        except Exception as exc:
            wrapped = WorldToolError(f"{name} failed: {type(exc).__name__}", "transport_error")
            last_error = wrapped
            _notify(attempt + 1, wrapped)
            if attempt >= max_attempts - 1:
                raise wrapped from exc
            sleep(delay_list[min(attempt, len(delay_list) - 1)])
    if last_error is not None:
        raise last_error
    raise WorldToolError(f"{name} failed", "unknown")
