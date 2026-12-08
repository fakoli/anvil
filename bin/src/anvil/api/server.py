"""HTTP request routing and error mapping for Anvil API v2."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote

from anvil.web import (
    MAX_CONFIG_BYTES,
    MAX_OUTPUT_BYTES,
    Repository,
    WebError,
    load_runtime_config,
    workspace_sources,
)

from .models import ApiV2Error, ScoreJobListResponseV2
from .reads import (
    build_bundles,
    build_catalog,
    build_conflicts,
    build_filesystem_browse,
    build_global_settings,
    build_harnesses_response,
    build_host_diagnostics,
    build_host_directory,
    build_inbox,
    build_merge_check,
    build_prd_document,
    build_repository_snapshot,
    build_task_inspection,
)
from .sse import DEFAULT_POLL_INTERVAL_SECONDS, stream_sse_events

if TYPE_CHECKING:
    from anvil.web import WebHTTPServer

_REPO_SNAPSHOT_RE = re.compile(r"^/api/v2/repositories/([0-9a-f]{24})/snapshot$")
_TASK_INSPECTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/tasks/([^/]+)/([^/]+)/inspection$"
)
_MERGE_CHECK_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/tasks/([^/]+)/([^/]+)/merge-check$"
)
_CONFLICTS_RE = re.compile(r"^/api/v2/repositories/([0-9a-f]{24})/conflicts$")
_PRD_DOC_RE = re.compile(r"^/api/v2/repositories/([0-9a-f]{24})/prds/([^/]+)$")
_BUNDLES_RE = re.compile(r"^/api/v2/repositories/([0-9a-f]{24})/bundles$")
_SCORE_JOBS_LIST_RE = re.compile(r"^/api/v2/repositories/([0-9a-f]{24})/score/jobs$")
_SCORE_JOB_RE = re.compile(r"^/api/v2/repositories/([0-9a-f]{24})/score/jobs/([^/]+)$")
_HEX_REPO_ID_RE = re.compile(r"^[0-9a-f]{24}$")


def _send_json(
    handler: BaseHTTPRequestHandler,
    body: bytes,
    *,
    status: int = 200,
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    if status == 503:
        handler.send_header("Retry-After", "1")
    handler.send_header(
        "Content-Security-Policy",
        "default-src 'none'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'",
    )
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        return


def _send_v2_error(
    handler: BaseHTTPRequestHandler,
    *,
    code: str,
    message: str,
    status: int,
) -> None:
    payload = json.dumps(
        {
            "ok": False,
            "error": {
                "code": code,
                "message": message,
            },
        }
    ).encode("utf-8")
    _send_json(handler, payload, status=status)


def _lookup_repository(config_path: Path, repository_id: str) -> Repository:
    repo = next(
        (
            item
            for item in load_runtime_config(config_path).repositories
            if item.id == repository_id
        ),
        None,
    )
    if repo is None:
        raise ApiV2Error(
            "repository_not_found",
            "Repository is not enrolled.",
            status_code=404,
        )
    return repo


def _reject_unexpected_query(query: str) -> None:
    if query:
        raise ApiV2Error(
            "invalid_request",
            "This endpoint does not accept query parameters.",
            status_code=400,
        )


def _parse_query_params(
    query: str,
    *,
    allowed_keys: frozenset[str],
    max_length: int = 1024,
    error_code: str = "invalid_request",
) -> dict[str, str]:
    if not query:
        return {}
    if len(query) > max_length:
        raise ApiV2Error(error_code, "Query string exceeds limit.", status_code=400)
    try:
        pairs = parse_qs(
            query,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=max(1, len(allowed_keys)),
            errors="strict",
        )
    except ValueError as exc:
        raise ApiV2Error(error_code, "Malformed query string.", status_code=400) from exc
    result: dict[str, str] = {}
    for key, values in pairs.items():
        if key not in allowed_keys or len(values) != 1:
            raise ApiV2Error(error_code, "Invalid query parameter.", status_code=400)
        result[key] = values[0]
    return result


def dispatch_api_v2_get(
    *,
    handler: BaseHTTPRequestHandler,
    server: WebHTTPServer,
    request_path: str,
    query: str,
    config_path: Path,
    allow_writes: bool,
    actor: str | None,
    shared_read: Callable[[Repository, str, dict[str, Any] | None], dict[str, Any]],
    csrf_token: str | None = None,
    read_index: Any = None,
) -> None:
    """Handle one GET request targeting /api/v2/... after origin verification."""
    try:
        def _cached(repo: Repository, key: str, compute: Callable[[], bytes]) -> bytes:
            if read_index is not None:
                return read_index.get_or_compute(repo, key, compute)
            return compute()

        if request_path == "/api/v2/catalog":
            _reject_unexpected_query(query)
            payload_bytes = build_catalog(
                load_runtime_config(config_path),
                allow_writes=allow_writes,
                actor=actor,
                csrf_token=csrf_token,
                sources=workspace_sources(config_path),
            ).model_dump_json().encode("utf-8")
        elif request_path == "/api/v2/hosts":
            _reject_unexpected_query(query)
            payload_bytes = (
                build_host_directory(load_runtime_config(config_path))
                .model_dump_json()
                .encode("utf-8")
            )
        elif request_path == "/api/v2/inbox":
            _reject_unexpected_query(query)
            payload_bytes = build_inbox(
                load_runtime_config(config_path),
                actor=(actor or "") if allow_writes else "",
                read_index=read_index,
            ).model_dump_json().encode("utf-8")
        elif request_path == "/api/v2/filesystem/browse":
            params = _parse_query_params(
                query,
                allowed_keys=frozenset({"path"}),
                max_length=2048,
            )
            payload_bytes = (
                build_filesystem_browse(
                    config_path,
                    params.get("path"),
                    allow_writes=allow_writes,
                )
                .model_dump_json()
                .encode("utf-8")
            )
        elif request_path == "/api/v2/settings":
            _reject_unexpected_query(query)
            payload_bytes = (
                build_global_settings(allow_writes=allow_writes)
                .model_dump_json()
                .encode("utf-8")
            )
        elif request_path == "/api/v2/harnesses":
            _reject_unexpected_query(query)
            payload_bytes = (
                build_harnesses_response(allow_writes=allow_writes)
                .model_dump_json()
                .encode("utf-8")
            )
        elif request_path == "/api/v2/host":
            _reject_unexpected_query(query)
            recent_fn = getattr(server, "recent_activity_logs", None)
            controller_logs = recent_fn() if callable(recent_fn) else None
            payload_bytes = (
                build_host_diagnostics(
                    load_runtime_config(config_path),
                    allow_writes=allow_writes,
                    actor=actor,
                    controller_logs=controller_logs,
                    score_jobs=getattr(server, "score_jobs", None),
                )
                .model_dump_json()
                .encode("utf-8")
            )
        elif request_path == "/api/v2/events":
            params = _parse_query_params(
                query,
                allowed_keys=frozenset({"repository_id"}),
                max_length=128,
            )
            repo_id = params.get("repository_id")
            if repo_id is not None:
                if _HEX_REPO_ID_RE.fullmatch(repo_id) is None:
                    raise ApiV2Error(
                        "invalid_identifier",
                        "Invalid repository_id parameter.",
                        status_code=400,
                    )
                _lookup_repository(config_path, repo_id)
            if not server.sse_slots.acquire(blocking=False):
                raise ApiV2Error(
                    "too_many_connections",
                    "Too many active event streams. Retry shortly.",
                    status_code=503,
                )
            try:
                handler.close_connection = True
                record_fn = getattr(server, "record_activity", None)
                if callable(record_fn):
                    record_fn(
                        action="sse.connected",
                        repository_id=repo_id,
                        message=f"SSE frontier stream opened ({repo_id or 'all repositories'}).",
                    )
                release_fn = getattr(server, "release_request_slot_for_sse", None)
                if callable(release_fn):
                    release_fn()
                poll_interval = float(
                    getattr(server, "sse_poll_interval", DEFAULT_POLL_INTERVAL_SECONDS)
                )
                stream_sse_events(
                    handler,
                    server,
                    config_path=config_path,
                    shutdown_event=server.shutdown_event,
                    repository_id=repo_id,
                    poll_interval=poll_interval,
                    score_jobs=getattr(server, "score_jobs", None),
                )
            finally:
                server.sse_slots.release()
            return
        elif (match := _REPO_SNAPSHOT_RE.fullmatch(request_path)) is not None:
            _reject_unexpected_query(query)
            repository = _lookup_repository(config_path, match[1])
            repo_source = workspace_sources(config_path).get(repository.id, "config")
            payload_bytes = _cached(
                repository,
                f"snapshot:{int(allow_writes)}:{actor or ''}:{repo_source}",
                lambda: build_repository_snapshot(
                    repository,
                    allow_writes=allow_writes,
                    actor=actor,
                    shared_reader=shared_read,
                    source=repo_source,
                ).model_dump_json().encode("utf-8"),
            )
        elif (match := _TASK_INSPECTION_RE.fullmatch(request_path)) is not None:
            _reject_unexpected_query(query)
            repository = _lookup_repository(config_path, match[1])
            prd_seg = unquote(match[2])
            task_seg = unquote(match[3])
            payload_bytes = _cached(
                repository,
                f"task:{prd_seg}:{task_seg}:{int(allow_writes)}:{actor or ''}",
                lambda: build_task_inspection(
                    repository,
                    prd_seg,
                    task_seg,
                    allow_writes=allow_writes,
                    actor=actor,
                ).model_dump_json().encode("utf-8"),
            )
        elif (match := _MERGE_CHECK_RE.fullmatch(request_path)) is not None:
            _reject_unexpected_query(query)
            repository = _lookup_repository(config_path, match[1])
            payload_bytes = build_merge_check(
                repository,
                unquote(match[2]),
                unquote(match[3]),
            ).model_dump_json().encode("utf-8")
        elif (match := _CONFLICTS_RE.fullmatch(request_path)) is not None:
            params = _parse_query_params(
                query,
                allowed_keys=frozenset({"prd_id"}),
                max_length=256,
            )
            repository = _lookup_repository(config_path, match[1])
            prd_filter = params.get("prd_id")
            payload_bytes = _cached(
                repository,
                f"conflicts:{prd_filter or ''}",
                lambda: build_conflicts(
                    repository,
                    prd_id=prd_filter,
                ).model_dump_json().encode("utf-8"),
            )
        elif (match := _PRD_DOC_RE.fullmatch(request_path)) is not None:
            _reject_unexpected_query(query)
            repository = _lookup_repository(config_path, match[1])
            prd_seg = unquote(match[2])
            payload_bytes = _cached(
                repository,
                f"prd:{prd_seg}",
                lambda: (
                    build_prd_document(repository, prd_seg)
                    .model_dump_json()
                    .encode("utf-8")
                ),
            )
        elif (match := _BUNDLES_RE.fullmatch(request_path)) is not None:
            params = _parse_query_params(
                query,
                allowed_keys=frozenset({"prd_id", "after_bundle_id"}),
                max_length=1024,
                error_code="invalid_batch_query",
            )
            repository = _lookup_repository(config_path, match[1])
            prd_filter = params.get("prd_id")
            after_cursor = params.get("after_bundle_id")
            eff_actor = actor or "viewer"
            payload_bytes = _cached(
                repository,
                f"bundles:{prd_filter or ''}:{after_cursor or ''}:{eff_actor}",
                lambda: build_bundles(
                    repository,
                    prd_id=prd_filter,
                    after_bundle_id=after_cursor,
                    actor=eff_actor,
                ).model_dump_json().encode("utf-8"),
            )
        elif (match := _SCORE_JOBS_LIST_RE.fullmatch(request_path)) is not None:
            _reject_unexpected_query(query)
            repository = _lookup_repository(config_path, match[1])
            score_jobs = getattr(server, "score_jobs", None)
            jobs = score_jobs.list_for_repo(repository.id) if score_jobs is not None else []
            payload_bytes = (
                ScoreJobListResponseV2(repository_id=repository.id, jobs=jobs)
                .model_dump_json()
                .encode("utf-8")
            )
        elif (match := _SCORE_JOB_RE.fullmatch(request_path)) is not None:
            _reject_unexpected_query(query)
            repository = _lookup_repository(config_path, match[1])
            score_jobs = getattr(server, "score_jobs", None)
            if score_jobs is None:
                raise ApiV2Error("job_not_found", "Scoring job was not found.", status_code=404)
            payload_bytes = (
                score_jobs.get(repository.id, unquote(match[2]))
                .model_dump_json()
                .encode("utf-8")
            )
        else:
            _send_v2_error(
                handler,
                code="not_found",
                message="API v2 endpoint not found.",
                status=404,
            )
            return

        if len(payload_bytes) > MAX_OUTPUT_BYTES + MAX_CONFIG_BYTES:
            raise ApiV2Error(
                "response_limit",
                "API v2 response exceeds its bounded budget.",
                status_code=502,
            )
        _send_json(handler, payload_bytes, status=200)
    except ApiV2Error as exc:
        _send_v2_error(
            handler,
            code=exc.code,
            message=str(exc),
            status=exc.status_code,
        )
    except WebError as exc:
        status = 503 if exc.code == "busy" else 502
        _send_v2_error(
            handler,
            code=exc.code,
            message="Repository request failed.",
            status=status,
        )
