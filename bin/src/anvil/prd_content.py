"""Fail-closed, side-effect-free access to persisted PRD source bytes.

Section selectors are case-sensitive slash-delimited ATX heading paths.  Path
segments use JSON Pointer escaping: ``~0`` denotes ``~`` and ``~1`` denotes
``/``; every other tilde escape is invalid.  The document title (level 1) is
not part of a path; ``Goals/Primary`` selects the
``### Primary`` subsection beneath ``## Goals``.  Headings inside fenced code
blocks are inert.  Duplicate or overlapping selections are refused, and
selected sections are returned in source order without inserted bytes.

The v1 content digest is SHA-256 over::

    b"anvil.prd-content.v1\0" + source_digest_ascii + b"\0" +
    canonical_json(selector) + b"\0" + returned_source_bytes

The explicit full-document selector is ``{"kind":"full","paths":[]}``.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from anvil.project_snapshot import (
    ProjectSnapshotError,
    validate_converged_event_log,
    verify_event_log_identity,
)
from anvil.read_contracts import (
    PRD_CONTENT_OPERATION_ID,
    PRD_CONTENT_OPERATION_VERSION,
    PRD_CONTENT_SCHEMA_ID,
    PROVIDER_LIMITS_V1,
    PrdScopedRefV1,
    ReadErrorCode,
    ReadErrorV1,
)
from anvil.state.backend import SchemaMismatch, SchemaProbeFailed
from anvil.state.hashing import canonical_json_bytes
from anvil.state.payloads import PlanningBatchAppliedPayload
from anvil.state.sqlite import query_only_transaction

PRD_CONTENT_DIGEST_DOMAIN = b"anvil.prd-content.v1\0"
MAX_SECTION_SELECTORS = 128
MAX_SECTION_SELECTOR_BYTES = 4096
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SEGMENT_RE = re.compile(r"^(?:[^/~\x00-\x1f\x7f]|~[01])+$")
_ATX_RE = re.compile(rb"^[ ]{0,3}(#{1,6})(?:[ \t]+|$)(.*?)(?:\r?\n)?$")
_FENCE_RE = re.compile(rb"^[ ]{0,3}(`{3,}|~{3,})(.*?)(?:\r?\n)?$")


class PrdContentResponseV1(BaseModel):
    """Closed successful wire document for ``state.prd.content`` v1."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    operation_id: Literal["state.prd.content"] = PRD_CONTENT_OPERATION_ID
    operation_version: Literal[1] = PRD_CONTENT_OPERATION_VERSION
    schema_id: Literal["anvil.state.prd-content.v1"] = PRD_CONTENT_SCHEMA_ID
    prd_ref: PrdScopedRefV1
    prd_revision: int = Field(ge=1)
    digest_algorithm: Literal["sha256"] = "sha256"
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_size_bytes: int = Field(ge=0)
    returned_size_bytes: int = Field(ge=0)
    encoding: Literal["utf-8"] = "utf-8"
    selected_sections: list[str] = Field(max_length=MAX_SECTION_SELECTORS)
    applied_limit_bytes: int = Field(ge=1)
    truncated: Literal[False] = False
    content: str


class PrdContentRefusal(Exception):
    """A closed refusal that contains no source bytes or exception text."""

    def __init__(self, error: ReadErrorV1) -> None:
        self.error = error
        super().__init__(error.code.value)


@dataclass(frozen=True)
class _Heading:
    path: str
    level: int
    start: int
    end: int


def _refuse(
    code: ReadErrorCode,
    *,
    field: str | None = None,
    actual: int | None = None,
    limit: int | None = None,
) -> PrdContentRefusal:
    return PrdContentRefusal(
        ReadErrorV1(code=code, field=field, actual=actual, limit=limit)
    )


def _validated_max_bytes(max_bytes: int | None) -> int:
    ceiling = PROVIDER_LIMITS_V1.max_prd_content_bytes
    if max_bytes is None:
        return ceiling
    if type(max_bytes) is not int or not 1 <= max_bytes <= ceiling:
        raise _refuse(
            ReadErrorCode.invalid_request,
            field="request",
            actual=max_bytes if type(max_bytes) is int and max_bytes >= 0 else None,
            limit=ceiling,
        )
    return max_bytes


def _validated_request(
    prd_id: str,
    *,
    sections: list[str] | None,
    expected_digest: str | None,
    max_bytes: int | None,
) -> tuple[PrdScopedRefV1, list[str], str | None, int]:
    try:
        ref = PrdScopedRefV1(prd_id=prd_id)
    except (TypeError, ValueError) as exc:
        raise _refuse(ReadErrorCode.invalid_identifier, field="prd_id") from exc

    if expected_digest is not None and not _SHA256_RE.fullmatch(expected_digest):
        raise _refuse(ReadErrorCode.invalid_request, field="expected_digest")

    applied_limit = _validated_max_bytes(max_bytes)

    selected = list(sections or [])
    if len(selected) > MAX_SECTION_SELECTORS:
        raise _refuse(
            ReadErrorCode.limit_exceeded,
            field="sections",
            actual=len(selected),
            limit=MAX_SECTION_SELECTORS,
        )
    seen: set[str] = set()
    for selector in selected:
        if type(selector) is not str:
            raise _refuse(ReadErrorCode.invalid_section, field="sections")
        try:
            encoded = selector.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _refuse(ReadErrorCode.invalid_section, field="sections") from exc
        segments = selector.split("/")
        if (
            not selector
            or len(encoded) > MAX_SECTION_SELECTOR_BYTES
            or any(
                not segment
                or segment != segment.strip()
                or segment in {".", ".."}
                or _SEGMENT_RE.fullmatch(segment) is None
                or any(
                    unicodedata.category(character) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
                    for character in segment
                )
                for segment in segments
            )
            or selector in seen
        ):
            raise _refuse(ReadErrorCode.invalid_section, field="sections")
        seen.add(selector)
    return ref, selected, expected_digest, applied_limit


def validate_prd_content_request(
    prd_id: str,
    *,
    sections: list[str] | None = None,
    expected_digest: str | None = None,
    max_bytes: int | None = None,
) -> None:
    """Validate every caller-controlled field without opening project state."""
    _validated_request(
        prd_id,
        sections=sections,
        expected_digest=expected_digest,
        max_bytes=max_bytes,
    )


def parse_prd_content_limit(value: str | None) -> int | None:
    """Parse the CLI limit inside the command's closed JSON boundary."""
    if value is None:
        return None
    if not value or len(value) > 10 or not value.isascii() or not value.isdecimal():
        raise _refuse(ReadErrorCode.invalid_request, field="request")
    parsed = int(value)
    if not 1 <= parsed <= PROVIDER_LIMITS_V1.max_prd_content_bytes:
        raise _refuse(
            ReadErrorCode.invalid_request,
            field="request",
            actual=parsed,
            limit=PROVIDER_LIMITS_V1.max_prd_content_bytes,
        )
    return parsed


def _validated_source(row: sqlite3.Row) -> tuple[bytes, str, int]:
    revision = row["revision"]
    source = row["source_bytes"]
    digest = row["source_sha256"]
    size = row["source_size_bytes"]
    if (
        type(revision) is not int
        or revision < 1
        or row["provenance_state"] != "available"
        or row["content_available"] != 1
        or source is None
        or digest is None
        or size is None
        or row["source_encoding"] != "utf-8"
        or row["source_revision"] != revision
    ):
        raise _refuse(ReadErrorCode.content_unavailable, field="content")
    try:
        source_bytes = bytes(source)
    except (TypeError, ValueError) as exc:
        raise _refuse(ReadErrorCode.source_drift, field="content") from exc
    if (
        type(size) is not int
        or size != len(source_bytes)
        or size > PROVIDER_LIMITS_V1.max_prd_content_bytes
        or not isinstance(digest, str)
        or _SHA256_RE.fullmatch(digest) is None
        or hashlib.sha256(source_bytes).hexdigest() != digest
    ):
        raise _refuse(ReadErrorCode.source_drift, field="content")
    return source_bytes, digest, revision


def _validated_utf8_source(row: sqlite3.Row) -> tuple[bytes, str, int]:
    source, source_digest, revision = _validated_source(row)
    try:
        source.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _refuse(ReadErrorCode.invalid_utf8, field="content") from exc
    return source, source_digest, revision


def _collect_projected_source_bindings(
    connection: sqlite3.Connection,
    needed_keys: set[tuple[str, int]],
) -> dict[tuple[str, int], list[tuple[bytes, str]]]:
    if not needed_keys:
        return {}
    needed_prd_ids = {prd_id for prd_id, _ in needed_keys}
    bindings: dict[tuple[str, int], list[tuple[bytes, str]]] = {}
    try:
        rows = connection.execute(
            "SELECT action, payload_json FROM events "
            "WHERE action IN ('prd.parsed', 'prd.revised', 'planning.batch_applied')"
        )
        for action, payload_json in rows:
            payload = json.loads(payload_json)
            if not isinstance(payload, dict):
                continue
            if action == "planning.batch_applied":
                batch = PlanningBatchAppliedPayload.model_validate(payload)
                if batch.prd_id not in needed_prd_ids:
                    continue
                operation = next(
                    (
                        item
                        for item in batch.operations
                        if item.action in {"prd.parsed", "prd.revised"}
                    ),
                    None,
                )
                if operation is None:
                    continue
                action, payload = operation.action, operation.payload_json
            event_prd_id = payload.get("prd_id", "default")
            event_revision = (
                1 if action == "prd.parsed" else payload.get("revision")
            )
            if not isinstance(event_prd_id, str) or type(event_revision) is not int:
                continue
            key = (event_prd_id, event_revision)
            if key not in needed_keys:
                continue
            source_text = payload.get("source_text")
            if not isinstance(source_text, str):
                continue
            try:
                event_source = source_text.encode("utf-8", errors="strict")
            except UnicodeEncodeError:
                continue
            source_sha256 = payload.get("source_sha256")
            if (
                isinstance(source_sha256, str)
                and payload.get("source_size_bytes") == len(event_source)
                and payload.get("source_encoding") == "utf-8"
                and payload.get("source_revision") == event_revision
                and payload.get("provenance_state") == "available"
                and payload.get("content_available") is True
            ):
                bindings.setdefault(key, []).append((event_source, source_sha256))
    except (sqlite3.Error, TypeError, ValueError) as exc:
        raise _refuse(ReadErrorCode.projection_not_converged, field="projection") from exc
    return bindings


def _source_matches_bindings(
    bindings: dict[tuple[str, int], list[tuple[bytes, str]]],
    prd_id: str,
    revision: int,
    source: bytes,
    source_digest: str,
) -> bool:
    return any(
        event_source == source and event_sha256 == source_digest
        for event_source, event_sha256 in bindings.get((prd_id, revision), ())
    )


def _source_binding_is_projected(
    connection: sqlite3.Connection,
    ref: PrdScopedRefV1,
    source: bytes,
    source_digest: str,
    revision: int,
) -> bool:
    bindings = _collect_projected_source_bindings(connection, {(ref.prd_id, revision)})
    return _source_matches_bindings(
        bindings, ref.prd_id, revision, source, source_digest
    )


def _heading_text(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = re.sub(r"[ \t]+#+[ \t]*$", "", text).strip(" \t")
    return text or None


def _selector_segment(title: str) -> str:
    return title.replace("~", "~0").replace("/", "~1")


def _section_index(source: bytes) -> dict[str, list[_Heading]]:
    lines = source.splitlines(keepends=True)
    offsets: list[int] = []
    position = 0
    for line in lines:
        offsets.append(position)
        position += len(line)

    raw_headings: list[tuple[str, int, int]] = []
    stack: list[tuple[int, str]] = []
    fence_char: bytes | None = None
    fence_size = 0
    for offset, line in zip(offsets, lines, strict=True):
        fence = _FENCE_RE.match(line)
        if fence is not None:
            marker = fence.group(1)
            tail = fence.group(2).strip()
            if fence_char is None:
                fence_char, fence_size = marker[:1], len(marker)
                continue
            if marker[:1] == fence_char and len(marker) >= fence_size and not tail:
                fence_char, fence_size = None, 0
                continue
        if fence_char is not None:
            continue
        match = _ATX_RE.match(line)
        if match is None:
            continue
        level = len(match.group(1))
        title = _heading_text(match.group(2))
        if title is None:
            continue
        if level == 1:
            stack.clear()
            continue
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, _selector_segment(title)))
        raw_headings.append(("/".join(part for _, part in stack), level, offset))

    index: dict[str, list[_Heading]] = {}
    for item_index, (path, level, start) in enumerate(raw_headings):
        end = len(source)
        for _, following_level, following_start in raw_headings[item_index + 1 :]:
            if following_level <= level:
                end = following_start
                break
        index.setdefault(path, []).append(_Heading(path, level, start, end))
    return index


def _select(source: bytes, requested: list[str]) -> tuple[bytes, list[str], dict[str, Any]]:
    if not requested:
        return source, [], {"kind": "full", "paths": []}
    index = _section_index(source)
    headings: list[_Heading] = []
    for selector in requested:
        matches = index.get(selector, [])
        if len(matches) != 1:
            raise _refuse(ReadErrorCode.invalid_section, field="sections")
        headings.append(matches[0])
    headings.sort(key=lambda heading: heading.start)
    if any(left.end > right.start for left, right in zip(headings, headings[1:], strict=False)):
        raise _refuse(ReadErrorCode.invalid_section, field="sections")
    ordered = [heading.path for heading in headings]
    returned = b"".join(source[heading.start : heading.end] for heading in headings)
    return returned, ordered, {"kind": "sections", "paths": ordered}


def _content_digest(source_digest: str, selector: dict[str, Any], content: bytes) -> str:
    preimage = (
        PRD_CONTENT_DIGEST_DOMAIN
        + source_digest.encode("ascii")
        + b"\0"
        + canonical_json_bytes(selector)
        + b"\0"
        + content
    )
    return hashlib.sha256(preimage).hexdigest()


@contextmanager
def _translated_read_errors() -> Iterator[None]:
    try:
        yield
    except PrdContentRefusal:
        raise
    except ProjectSnapshotError as exc:
        if isinstance(exc.error, ReadErrorV1):
            raise PrdContentRefusal(exc.error) from exc
        raise _refuse(
            ReadErrorCode.projection_not_converged, field="projection"
        ) from exc
    except FileNotFoundError as exc:
        raise _refuse(ReadErrorCode.state_unavailable, field="state") from exc
    except SchemaProbeFailed as exc:
        raise _refuse(
            ReadErrorCode.projection_not_converged, field="projection"
        ) from exc
    except SchemaMismatch as exc:
        raise _refuse(ReadErrorCode.schema_incompatible, field="schema") from exc
    except (sqlite3.Error, OSError) as exc:
        raise _refuse(ReadErrorCode.state_unavailable, field="state") from exc


def _build_prd_content_response(
    *,
    ref: PrdScopedRefV1,
    revision: int,
    source: bytes,
    source_digest: str,
    requested: list[str],
    expected: str | None,
    applied_limit: int,
) -> PrdContentResponseV1:
    if expected is not None and expected != source_digest:
        raise _refuse(ReadErrorCode.stale_digest, field="expected_digest")
    returned, ordered, canonical_selector = _select(source, requested)
    if len(returned) > applied_limit:
        raise _refuse(
            ReadErrorCode.limit_exceeded,
            field="content",
            actual=len(returned),
            limit=applied_limit,
        )
    try:
        content = returned.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _refuse(ReadErrorCode.invalid_utf8, field="content") from exc
    return PrdContentResponseV1(
        prd_ref=ref,
        prd_revision=revision,
        source_digest=source_digest,
        content_digest=_content_digest(source_digest, canonical_selector, returned),
        source_size_bytes=len(source),
        returned_size_bytes=len(returned),
        selected_sections=ordered,
        applied_limit_bytes=applied_limit,
        content=content,
    )


def read_prd_contents_in_transaction(
    connection: sqlite3.Connection,
    events_fh: Any,
    prd_ids: Sequence[str],
    *,
    max_bytes: int | None = None,
) -> dict[str, PrdContentResponseV1 | PrdContentRefusal]:
    """Read multiple persisted PRD sources in one validated transaction."""
    applied_limit = _validated_max_bytes(max_bytes)
    if not prd_ids:
        return {}

    results: dict[str, PrdContentResponseV1 | PrdContentRefusal] = {}
    valid_refs: dict[str, PrdScopedRefV1] = {}
    for prd_id in prd_ids:
        if prd_id in results or prd_id in valid_refs:
            continue
        try:
            valid_refs[prd_id] = PrdScopedRefV1(prd_id=prd_id)
        except (TypeError, ValueError):
            results[prd_id] = _refuse(ReadErrorCode.invalid_identifier, field="prd_id")

    if not valid_refs:
        return results

    with _translated_read_errors():
        event_identity = validate_converged_event_log(connection, events_fh)
        unique_ids = tuple(valid_refs)
        columns = (
            "SELECT id, revision, source_bytes, source_sha256, "
            "source_size_bytes, source_encoding, source_revision, "
            "provenance_state, content_available FROM prds"
        )
        if len(unique_ids) <= 900:
            placeholders = ",".join("?" for _ in unique_ids)
            rows = connection.execute(
                f"{columns} WHERE id IN ({placeholders})",  # noqa: S608
                unique_ids,
            ).fetchall()
        else:
            rows = connection.execute(columns).fetchall()
        rows_by_id = {row["id"]: row for row in rows}

        candidates: dict[str, tuple[PrdScopedRefV1, bytes, str, int]] = {}
        for prd_id, ref in valid_refs.items():
            row = rows_by_id.get(prd_id)
            if row is None:
                results[prd_id] = _refuse(ReadErrorCode.prd_not_found, field="prd_id")
                continue
            try:
                source, source_digest, revision = _validated_utf8_source(row)
            except PrdContentRefusal as exc:
                results[prd_id] = exc
                continue
            candidates[prd_id] = (ref, source, source_digest, revision)

        needed_keys = {
            (ref.prd_id, revision) for ref, _, _, revision in candidates.values()
        }
        bindings = _collect_projected_source_bindings(connection, needed_keys)

        for prd_id, (ref, source, source_digest, revision) in candidates.items():
            if not _source_matches_bindings(
                bindings, ref.prd_id, revision, source, source_digest
            ):
                results[prd_id] = _refuse(
                    ReadErrorCode.projection_not_converged, field="projection"
                )
                continue
            try:
                results[prd_id] = _build_prd_content_response(
                    ref=ref,
                    revision=revision,
                    source=source,
                    source_digest=source_digest,
                    requested=[],
                    expected=None,
                    applied_limit=applied_limit,
                )
            except PrdContentRefusal as exc:
                results[prd_id] = exc

        verify_event_log_identity(events_fh, event_identity)
    return results


def read_prd_content(
    state_dir: Path,
    prd_id: str,
    *,
    sections: list[str] | None = None,
    expected_digest: str | None = None,
    max_bytes: int | None = None,
) -> PrdContentResponseV1:
    """Read one persisted PRD source through the closed v1 contract."""
    ref, requested, expected, applied_limit = _validated_request(
        prd_id,
        sections=sections,
        expected_digest=expected_digest,
        max_bytes=max_bytes,
    )
    with _translated_read_errors():
        with query_only_transaction(
            state_dir / "state.db",
            state_dir / "events.jsonl",
        ) as (connection, events_fh):
            event_identity = validate_converged_event_log(connection, events_fh)
            row = connection.execute(
                "SELECT id, revision, source_bytes, source_sha256, "
                "source_size_bytes, source_encoding, source_revision, "
                "provenance_state, content_available FROM prds WHERE id = ?",
                (ref.prd_id,),
            ).fetchone()
            if row is None:
                raise _refuse(ReadErrorCode.prd_not_found, field="prd_id")
            source, source_digest, revision = _validated_utf8_source(row)
            if not _source_binding_is_projected(
                connection, ref, source, source_digest, revision
            ):
                raise _refuse(
                    ReadErrorCode.projection_not_converged, field="projection"
                )
            response = _build_prd_content_response(
                ref=ref,
                revision=revision,
                source=source,
                source_digest=source_digest,
                requested=requested,
                expected=expected,
                applied_limit=applied_limit,
            )
            verify_event_log_identity(events_fh, event_identity)
            return response


__all__ = [
    "MAX_SECTION_SELECTORS",
    "PRD_CONTENT_DIGEST_DOMAIN",
    "PrdContentRefusal",
    "PrdContentResponseV1",
    "parse_prd_content_limit",
    "read_prd_content",
    "read_prd_contents_in_transaction",
    "validate_prd_content_request",
]
