"""Hardened same-origin API v2 reverse proxy for gateway-managed remote hosts."""

from __future__ import annotations

import asyncio
import json
import re
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

import httpx

from anvil.web import (
    MAX_CONFIG_BYTES,
    MAX_OUTPUT_BYTES,
    RemoteHost,
    WebError,
    load_config,
)

from .server import _send_json, _send_v2_error
from .sse import _client_disconnected

if TYPE_CHECKING:
    from anvil.web import WebHTTPServer

_PROXY_PATH_RE = re.compile(
    r"^/hosts/([a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?)(/api/v2(?:/.*)?)$"
)
_MAX_PROXY_RESPONSE_BYTES = MAX_OUTPUT_BYTES + MAX_CONFIG_BYTES
_MAX_SSE_ERROR_BYTES = 65_536
_SSE_WATCH_INTERVAL_SECONDS = 0.2
_SSE_READ_TIMEOUT_SECONDS = 25.0


def _has_control_or_space(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _parse_proxy_target(request_path: str) -> tuple[str, str] | None:
    match = _PROXY_PATH_RE.fullmatch(request_path)
    if match is None:
        return None
    host_id, subpath = match[1], match[2]
    if not subpath.startswith("/api/v2/"):
        return None
    decoded = unquote(subpath)
    raw_segments = subpath.split("/")
    decoded_segments = decoded.split("/")
    if (
        "." in raw_segments
        or "." in decoded_segments
        or ".." in raw_segments
        or ".." in decoded_segments
        or any(ch in subpath or ch in decoded for ch in ("\\", "\x00", "#", "?"))
        or _has_control_or_space(subpath)
        or _has_control_or_space(decoded)
        or "//" in subpath
        or "//" in decoded
        or decoded.startswith("/hosts/")
        or "/hosts/" in decoded
    ):
        return None
    return host_id, subpath


def is_proxy_revision_path(request_path: str) -> bool:
    """Return True when a proxied POST targets a revision-sized payload endpoint."""
    parsed = _parse_proxy_target(request_path)
    if parsed is None:
        return False
    subpath = parsed[1]
    return subpath.endswith("/revise") or subpath.endswith("/prds/create/preview")


def _lookup_remote_host(config_path: Path, host_id: str) -> RemoteHost | None:
    return next(
        (host for host in load_config(config_path).remote_hosts if host.id == host_id),
        None,
    )


def _outbound_headers(
    remote: RemoteHost,
    *,
    accept: str,
    content_type: str | None = None,
    csrf_token: str | None = None,
    last_event_id: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {
        "Host": urlsplit(remote.base_url).netloc,
        "Origin": remote.base_url,
        "Accept": accept,
        "Accept-Encoding": "identity",
    }
    if content_type is not None:
        headers["Content-Type"] = content_type
    if csrf_token is not None:
        headers["X-Anvil-CSRF"] = csrf_token
    if last_event_id is not None:
        headers["Last-Event-ID"] = last_event_id
    return headers


def _read_bounded_bytes(response: httpx.Response, *, limit: int) -> bytes | None:
    buffer = bytearray()
    for chunk in response.iter_bytes():
        buffer.extend(chunk)
        if len(buffer) > limit:
            return None
    return bytes(buffer)


def _forward_upstream_response(
    handler: BaseHTTPRequestHandler,
    response: httpx.Response,
    *,
    limit: int = _MAX_PROXY_RESPONSE_BYTES,
) -> None:
    if 300 <= response.status_code < 400 or response.is_redirect:
        _send_v2_error(
            handler,
            code="remote_redirect_refused",
            message="Remote host returned an unexpected HTTP redirect.",
            status=502,
        )
        return
    content_type = (response.headers.get("content-type") or "").lower()
    if response.status_code < 400 and "application/json" not in content_type:
        _send_v2_error(
            handler,
            code="remote_invalid_response",
            message=f"Remote host returned non-JSON HTTP {response.status_code}.",
            status=502,
        )
        return
    body = _read_bounded_bytes(response, limit=limit)
    if body is None:
        _send_v2_error(
            handler,
            code="remote_response_limit",
            message="Remote host response exceeded the bounded budget.",
            status=502,
        )
        return
    if "application/json" not in content_type:
        code_map = {
            400: "invalid_request",
            403: "forbidden",
            404: "not_found",
            405: "method_not_allowed",
            409: "conflict",
            413: "payload_too_large",
            503: "busy",
        }
        _send_v2_error(
            handler,
            code=code_map.get(response.status_code, f"http_{response.status_code}"),
            message=f"Remote host returned HTTP {response.status_code}.",
            status=response.status_code,
        )
        return
    try:
        json.loads(body)
    except (ValueError, TypeError, RecursionError):
        _send_v2_error(
            handler,
            code="remote_invalid_response",
            message="Remote host returned malformed JSON.",
            status=502,
        )
        return
    _send_json(handler, body, status=response.status_code)


def _proxy_single_request(
    handler: BaseHTTPRequestHandler,
    *,
    method: str,
    remote: RemoteHost,
    subpath: str,
    query: str,
    headers: dict[str, str],
    body: bytes | None = None,
) -> None:
    upstream_url = f"{remote.base_url}{subpath}" + (f"?{query}" if query else "")
    timeout = httpx.Timeout(connect=5.0, read=60.0, write=15.0, pool=5.0)
    try:
        with httpx.Client(
            follow_redirects=False,
            trust_env=False,
            timeout=timeout,
        ) as client:
            with client.stream(
                method,
                upstream_url,
                headers=headers,
                content=body,
            ) as response:
                _forward_upstream_response(handler, response)
    except httpx.InvalidURL:
        _send_v2_error(
            handler,
            code="invalid_request",
            message="Invalid proxied URL or query.",
            status=400,
        )
    except httpx.TimeoutException:
        _send_v2_error(
            handler,
            code="remote_host_timeout",
            message=f"Remote host '{remote.label}' timed out.",
            status=504,
        )
    except httpx.HTTPError:
        _send_v2_error(
            handler,
            code="remote_host_unreachable",
            message=f"Remote host '{remote.label}' is unreachable.",
            status=502,
        )


async def _stream_proxied_sse_async(
    handler: BaseHTTPRequestHandler,
    server: WebHTTPServer,
    *,
    remote: RemoteHost,
    subpath: str,
    query: str,
    headers: dict[str, str],
) -> None:
    upstream_url = f"{remote.base_url}{subpath}" + (f"?{query}" if query else "")
    timeout = httpx.Timeout(
        connect=5.0,
        read=_SSE_READ_TIMEOUT_SECONDS,
        write=15.0,
        pool=5.0,
    )
    headers_sent = False
    try:
        async with httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=timeout,
        ) as client:
            async with client.stream("GET", upstream_url, headers=headers) as response:
                if 300 <= response.status_code < 400 or response.is_redirect:
                    headers_sent = True
                    _send_v2_error(
                        handler,
                        code="remote_redirect_refused",
                        message="Remote host returned an unexpected HTTP redirect.",
                        status=502,
                    )
                    return
                if response.status_code != 200:
                    err_buf = bytearray()
                    too_large = False
                    async for chunk in response.aiter_bytes():
                        err_buf.extend(chunk)
                        if len(err_buf) > _MAX_SSE_ERROR_BYTES:
                            too_large = True
                            break
                    if too_large:
                        headers_sent = True
                        _send_v2_error(
                            handler,
                            code="remote_response_limit",
                            message="Remote host SSE error exceeded budget.",
                            status=502,
                        )
                        return
                    ctype = (response.headers.get("content-type") or "").lower()
                    if "application/json" in ctype:
                        try:
                            json.loads(err_buf)
                            headers_sent = True
                            _send_json(handler, bytes(err_buf), status=response.status_code)
                            return
                        except (ValueError, TypeError, RecursionError):
                            pass
                    headers_sent = True
                    _send_v2_error(
                        handler,
                        code=f"http_{response.status_code}",
                        message=f"Remote event stream returned HTTP {response.status_code}.",
                        status=response.status_code,
                    )
                    return

                ctype_ok = (response.headers.get("content-type") or "").lower()
                if "text/event-stream" not in ctype_ok:
                    headers_sent = True
                    _send_v2_error(
                        handler,
                        code="remote_invalid_response",
                        message="Remote host returned non-SSE content type.",
                        status=502,
                    )
                    return

                headers_sent = True
                handler.close_connection = True
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("Connection", "close")
                handler.send_header("X-Content-Type-Options", "nosniff")
                handler.send_header("X-Accel-Buffering", "no")
                handler.end_headers()
                handler.connection.settimeout(10.0)

                async def pump() -> None:
                    async for chunk in response.aiter_raw():
                        if not chunk:
                            continue
                        handler.wfile.write(chunk)
                        handler.wfile.flush()

                async def watch() -> None:
                    while not server.shutdown_event.is_set():
                        if _client_disconnected(handler.connection):
                            return
                        await asyncio.sleep(_SSE_WATCH_INTERVAL_SECONDS)

                pump_task = asyncio.create_task(pump())
                watch_task = asyncio.create_task(watch())
                try:
                    done, pending = await asyncio.wait(
                        {pump_task, watch_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    if pump_task in done:
                        exc = pump_task.exception()
                        if exc is not None and not isinstance(
                            exc,
                            (
                                BrokenPipeError,
                                ConnectionResetError,
                                TimeoutError,
                                OSError,
                                httpx.HTTPError,
                            ),
                        ):
                            raise exc
                finally:
                    for task in (pump_task, watch_task):
                        if not task.done():
                            task.cancel()
    except httpx.InvalidURL:
        if not headers_sent:
            _send_v2_error(
                handler,
                code="invalid_request",
                message="Invalid proxied SSE URL or query.",
                status=400,
            )
    except httpx.TimeoutException:
        if not headers_sent:
            _send_v2_error(
                handler,
                code="remote_host_timeout",
                message=f"Remote host '{remote.label}' timed out connecting to events.",
                status=504,
            )
    except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError, httpx.HTTPError):
        if not headers_sent:
            _send_v2_error(
                handler,
                code="remote_host_unreachable",
                message=f"Remote host '{remote.label}' is unreachable.",
                status=502,
            )


def _has_unsafe_query(query: str) -> bool:
    return (
        len(query) > 2048
        or "#" in query
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in query)
    )


def proxy_api_v2_get(
    *,
    handler: BaseHTTPRequestHandler,
    server: WebHTTPServer,
    request_path: str,
    query: str,
    config_path: Path,
) -> None:
    """Proxy one GET request targeting /hosts/<host_id>/api/v2/... to a configured remote host."""
    parsed = _parse_proxy_target(request_path)
    if parsed is None:
        _send_v2_error(
            handler,
            code="not_found",
            message="Unknown API v2 proxy endpoint.",
            status=404,
        )
        return
    if _has_unsafe_query(query):
        _send_v2_error(
            handler,
            code="invalid_request",
            message="Invalid proxy query string.",
            status=400,
        )
        return
    host_id, subpath = parsed
    try:
        remote = _lookup_remote_host(config_path, host_id)
    except WebError as error:
        _send_v2_error(handler, code=error.code, message=str(error), status=502)
        return
    if remote is None:
        _send_v2_error(
            handler,
            code="host_not_found",
            message="Remote host is not configured.",
            status=404,
        )
        return

    if subpath == "/api/v2/events":
        if not server.sse_slots.acquire(blocking=False):
            _send_v2_error(
                handler,
                code="too_many_connections",
                message="Too many active event streams. Retry shortly.",
                status=503,
            )
            return
        try:
            release_fn = getattr(server, "release_request_slot_for_sse", None)
            if callable(release_fn):
                release_fn()
            raw_last_event_id = handler.headers.get("Last-Event-ID")
            last_event_id = (
                raw_last_event_id
                if raw_last_event_id
                and len(handler.headers.get_all("Last-Event-ID", [])) == 1
                and len(raw_last_event_id) <= 128
                and all(0x20 <= ord(ch) <= 0x7E for ch in raw_last_event_id)
                else None
            )
            headers = _outbound_headers(
                remote,
                accept="text/event-stream",
                last_event_id=last_event_id,
            )
            asyncio.run(
                _stream_proxied_sse_async(
                    handler,
                    server,
                    remote=remote,
                    subpath=subpath,
                    query=query,
                    headers=headers,
                )
            )
        finally:
            server.sse_slots.release()
        return

    _proxy_single_request(
        handler,
        method="GET",
        remote=remote,
        subpath=subpath,
        query=query,
        headers=_outbound_headers(remote, accept="application/json"),
    )


def proxy_api_v2_post(
    *,
    handler: BaseHTTPRequestHandler,
    request_path: str,
    query: str,
    raw_body: bytes,
    csrf_token: str,
    content_type: str,
    config_path: Path,
) -> bool:
    """Proxy one POST mutation targeting /hosts/<host_id>/api/v2/... to a remote host."""
    parsed = _parse_proxy_target(request_path)
    if parsed is None:
        _send_v2_error(
            handler,
            code="not_found",
            message="Unknown API v2 proxy endpoint.",
            status=404,
        )
        return False
    if _has_unsafe_query(query):
        _send_v2_error(
            handler,
            code="invalid_request",
            message="Invalid proxy query string.",
            status=400,
        )
        return False
    host_id, subpath = parsed
    try:
        remote = _lookup_remote_host(config_path, host_id)
    except WebError as error:
        _send_v2_error(handler, code=error.code, message=str(error), status=502)
        return False
    if remote is None:
        _send_v2_error(
            handler,
            code="host_not_found",
            message="Remote host is not configured.",
            status=404,
        )
        return False
    _proxy_single_request(
        handler,
        method="POST",
        remote=remote,
        subpath=subpath,
        query=query,
        headers=_outbound_headers(
            remote,
            accept="application/json",
            content_type=content_type,
            csrf_token=csrf_token,
        ),
        body=raw_body,
    )
    return True
