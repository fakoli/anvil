"""Contract drift and conformance tests for OpenAPI 3.1.0 API v2 spec and shared design tokens."""

from __future__ import annotations

import http.client
import json
import re
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

import anvil.api.schema_export as schema_export
import anvil.api.server as api_server
import anvil.api.sse as api_sse
import anvil.api.writes as api_writes
import anvil.execution as anvil_execution
import anvil.web as web
import anvil.web_actions as web_actions
from anvil.cli import app
from anvil.cli._helpers import _resolve_state_dir
from anvil.web import WebConfig, enroll_repository

_ROOT = Path(__file__).resolve().parent.parent
_OPENAPI_PATH = _ROOT / "contracts" / "api-v2.openapi.json"
_TOKENS_PATH = _ROOT / "contracts" / "design-tokens.json"


def _collect_refs(node: Any) -> list[str]:
    refs: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                refs.append(value)
            else:
                refs.extend(_collect_refs(value))
    elif isinstance(node, list):
        for item in node:
            refs.extend(_collect_refs(item))
    return refs


def _validate_against_schema(
    instance: Any,
    schema: dict[str, Any],
    schemas: dict[str, Any],
    *,
    path: str = "$",
) -> None:
    if "$ref" in schema:
        target = schema["$ref"].removeprefix("#/components/schemas/")
        _validate_against_schema(instance, schemas[target], schemas, path=path)
        return
    for combinator in ("anyOf", "oneOf"):
        if combinator in schema:
            matches = 0
            errors: list[str] = []
            for option in schema[combinator]:
                try:
                    _validate_against_schema(instance, option, schemas, path=path)
                    matches += 1
                except AssertionError as exc:
                    errors.append(str(exc))
            if combinator == "anyOf":
                assert matches >= 1, f"{path}: failed anyOf: {errors}"
            else:
                assert matches == 1, f"{path}: expected 1 oneOf match, got {matches}: {errors}"
            return

    if "const" in schema:
        assert instance == schema["const"], f"{path}: {instance!r} != const {schema['const']!r}"
    if "enum" in schema:
        assert instance in schema["enum"], f"{path}: {instance!r} not in {schema['enum']!r}"

    expected_type = schema.get("type")
    if expected_type == "null":
        assert instance is None, f"{path}: expected null, got {instance!r}"
    elif expected_type == "boolean":
        assert isinstance(instance, bool), f"{path}: expected bool, got {type(instance).__name__}"
    elif expected_type == "integer":
        assert isinstance(instance, int) and not isinstance(instance, bool), path
        if "minimum" in schema:
            assert instance >= schema["minimum"], path
        if "maximum" in schema:
            assert instance <= schema["maximum"], path
    elif expected_type == "number":
        assert isinstance(instance, (int, float)) and not isinstance(instance, bool), path
        if "minimum" in schema:
            assert instance >= schema["minimum"], path
        if "maximum" in schema:
            assert instance <= schema["maximum"], path
    elif expected_type == "string":
        assert isinstance(instance, str), f"{path}: expected str, got {type(instance).__name__}"
        if "minLength" in schema:
            assert len(instance) >= schema["minLength"], path
        if "maxLength" in schema:
            assert len(instance) <= schema["maxLength"], path
        if "pattern" in schema:
            assert re.search(schema["pattern"], instance) is not None, (
                f"{path}: {instance!r} failed pattern {schema['pattern']!r}"
            )
    elif expected_type == "array":
        assert isinstance(instance, list), f"{path}: expected list, got {type(instance).__name__}"
        if "maxItems" in schema:
            assert len(instance) <= schema["maxItems"], path
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(instance):
                _validate_against_schema(item, item_schema, schemas, path=f"{path}[{idx}]")
    elif expected_type == "object":
        assert isinstance(instance, dict), f"{path}: expected dict, got {type(instance).__name__}"
        properties = schema.get("properties", {})
        for req in schema.get("required", ()):
            assert req in instance, f"{path}: missing required key {req!r}"
        additional = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in properties:
                _validate_against_schema(value, properties[key], schemas, path=f"{path}.{key}")
            elif additional is False:
                raise AssertionError(f"{path}: unexpected additional property {key!r}")
            elif isinstance(additional, dict):
                _validate_against_schema(value, additional, schemas, path=f"{path}.{key}")


def _relative_luminance(hex_color: str) -> float:
    assert re.fullmatch(r"#[0-9a-f]{6}", hex_color), hex_color
    channels = [int(hex_color[idx : idx + 2], 16) / 255.0 for idx in (1, 3, 5)]

    def linearize(value: float) -> float:
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    r, g, b = (linearize(channel) for channel in channels)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1, l2 = sorted((_relative_luminance(fg_hex), _relative_luminance(bg_hex)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def _blend_over(fg_hex: str, alpha: float, bg_hex: str) -> str:
    channels: list[str] = []
    for idx in (1, 3, 5):
        fg_c = int(fg_hex[idx : idx + 2], 16)
        bg_c = int(bg_hex[idx : idx + 2], 16)
        blended = round(fg_c * alpha + bg_c * (1.0 - alpha))
        channels.append(f"{blended:02x}")
    return "#" + "".join(channels)


@contextmanager
def _running_v2_server(config_path: Path) -> Any:
    server = web.make_server(
        config_path,
        port=0,
        allow_writes=True,
        actor="human",
        sse_poll_interval=0.05,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def _http_request(
    server: web.WebHTTPServer,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    csrf_token: str | None = None,
) -> tuple[int, Any]:
    origin = f"http://127.0.0.1:{server.server_port}"
    headers: dict[str, str] = {"Host": f"127.0.0.1:{server.server_port}", "Origin": origin}
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw_body))
    if csrf_token is not None:
        headers["X-Anvil-CSRF"] = csrf_token
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(text)
    finally:
        conn.close()


def test_openapi_contract_is_deterministic_and_drift_free(tmp_path: Path) -> None:
    rendered_first = schema_export.render_openapi_v2_json()
    rendered_second = schema_export.render_openapi_v2_json()
    assert rendered_first == rendered_second

    assert _OPENAPI_PATH.is_file(), f"Missing committed contract at {_OPENAPI_PATH}"
    committed = _OPENAPI_PATH.read_bytes()
    assert committed == rendered_first.encode("utf-8")
    assert schema_export.main(["--check", str(_OPENAPI_PATH)]) == 0

    proc = subprocess.run(
        [sys.executable, "-W", "error", "-m", "anvil.api.schema_export", "--check", str(_OPENAPI_PATH)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr

    crlf_drifted = tmp_path / "crlf.json"
    crlf_drifted.write_bytes(rendered_first.replace("\n", "\r\n").encode("utf-8"))
    assert schema_export.main(["--check", str(crlf_drifted)]) == 1

    drifted = tmp_path / "drifted.json"
    drifted.write_text('{"openapi": "0.0.0"}\n', encoding="utf-8")
    assert schema_export.main(["--check", str(drifted)]) == 1

    exported = tmp_path / "exported.json"
    assert schema_export.main(["--output", str(exported)]) == 0
    assert exported.read_bytes() == committed


def test_openapi_covers_all_v2_routes_and_resolves_all_refs() -> None:
    spec = json.loads(_OPENAPI_PATH.read_text(encoding="utf-8"))
    assert spec["openapi"] == "3.1.0"
    assert spec["servers"] == [
        {
            "url": f"http://127.0.0.1:{WebConfig().port}",
            "description": "Local Anvil loopback workbench daemon",
        }
    ]
    raw_text = _OPENAPI_PATH.read_text(encoding="utf-8")
    assert "localhost" not in raw_text.lower()
    assert str(Path.home()) not in raw_text
    assert '"$defs"' not in raw_text

    paths = spec["paths"]
    schemas = spec["components"]["schemas"]
    assert "AnvilCsrfHeader" in spec["components"]["securitySchemes"]

    sample_repo = "a" * 24
    sample_job = "b" * 32
    get_samples = [
        "/api/v2/catalog",
        "/api/v2/hosts",
        "/api/v2/inbox",
        "/api/v2/settings",
        "/api/v2/harnesses",
        "/api/v2/host",
        "/api/v2/events",
        "/api/v2/filesystem/browse",
        f"/api/v2/repositories/{sample_repo}/snapshot",
        f"/api/v2/repositories/{sample_repo}/conflicts",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/inspection",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/merge-check",
        f"/api/v2/repositories/{sample_repo}/prds/default",
        f"/api/v2/repositories/{sample_repo}/bundles",
        f"/api/v2/repositories/{sample_repo}/score/jobs",
        f"/api/v2/repositories/{sample_repo}/score/jobs/{sample_job}",
    ]
    post_samples = [
        "/api/v2/settings/preview",
        "/api/v2/settings/confirm",
        "/api/v2/repositories/open",
        f"/api/v2/repositories/{sample_repo}/close",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/revise",
        f"/api/v2/repositories/{sample_repo}/prds/default/revise",
        f"/api/v2/repositories/{sample_repo}/prds/create/preview",
        f"/api/v2/repositories/{sample_repo}/prds/create/confirm",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/preview",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/confirm",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/claim/renew/preview",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/claim/renew/confirm",
        f"/api/v2/repositories/{sample_repo}/prds/default/actions/preview",
        f"/api/v2/repositories/{sample_repo}/prds/default/actions/confirm",
        f"/api/v2/repositories/{sample_repo}/score/preview",
        f"/api/v2/repositories/{sample_repo}/score/confirm",
        f"/api/v2/repositories/{sample_repo}/plan/preview",
        f"/api/v2/repositories/{sample_repo}/plan/confirm",
        f"/api/v2/repositories/{sample_repo}/review-tasks/preview",
        f"/api/v2/repositories/{sample_repo}/review-tasks/confirm",
        f"/api/v2/repositories/{sample_repo}/bundles/create/preview",
        f"/api/v2/repositories/{sample_repo}/bundles/create/confirm",
        f"/api/v2/repositories/{sample_repo}/bundles/B001/checkpoint/preview",
        f"/api/v2/repositories/{sample_repo}/bundles/B001/checkpoint/confirm",
        f"/api/v2/repositories/{sample_repo}/bundles/B001/claim/preview",
        f"/api/v2/repositories/{sample_repo}/bundles/B001/claim/confirm",
        f"/api/v2/repositories/{sample_repo}/execution/preview",
        f"/api/v2/repositories/{sample_repo}/execution/confirm",
        f"/api/v2/repositories/{sample_repo}/execution/metadata/preview",
        f"/api/v2/repositories/{sample_repo}/execution/metadata/confirm",
    ]

    def _template_regex(path_template: str) -> re.Pattern[str]:
        escaped = re.sub(r"\{[^}]+\}", r"[^/]+", path_template)
        return re.compile(f"^{escaped}$")

    declared_gets = [_template_regex(p) for p, ops in paths.items() if "get" in ops]
    declared_posts = [_template_regex(p) for p, ops in paths.items() if "post" in ops]
    assert len(declared_gets) == len(get_samples)
    assert len(declared_posts) == len(post_samples)

    server_regexes = (
        api_server._REPO_SNAPSHOT_RE,
        api_server._CONFLICTS_RE,
        api_server._TASK_INSPECTION_RE,
        api_server._MERGE_CHECK_RE,
        api_server._PRD_DOC_RE,
        api_server._BUNDLES_RE,
        api_server._SCORE_JOBS_LIST_RE,
        api_server._SCORE_JOB_RE,
    )
    write_regexes = (
        api_writes._SETTINGS_ACTION_RE,
        api_writes._REPO_CLOSE_RE,
        api_writes._TASK_REVISE_RE,
        api_writes._PRD_REVISE_RE,
        api_writes._PRD_CREATE_RE,
        api_writes._TASK_ACTION_RE,
        api_writes._CLAIM_RENEW_RE,
        api_writes._PRD_ACTION_RE,
        api_writes._SCORE_ACTION_RE,
        api_writes._PLAN_ACTION_RE,
        api_writes._REVIEW_TASKS_ACTION_RE,
        api_writes._BUNDLE_CREATE_RE,
        api_writes._BUNDLE_CHECKPOINT_RE,
        api_writes._BUNDLE_CLAIM_RE,
        api_writes._EXECUTION_RE,
        api_writes._EXECUTION_META_RE,
    )

    for sample in get_samples:
        assert any(rx.fullmatch(sample) for rx in declared_gets), f"Missing GET path: {sample}"
        if sample not in {
            "/api/v2/catalog",
            "/api/v2/hosts",
            "/api/v2/inbox",
            "/api/v2/settings",
            "/api/v2/harnesses",
            "/api/v2/host",
            "/api/v2/events",
            "/api/v2/filesystem/browse",
        }:
            assert any(rx.fullmatch(sample) for rx in server_regexes), sample

    for sample in post_samples:
        assert any(rx.fullmatch(sample) for rx in declared_posts), f"Missing POST path: {sample}"
        if sample != "/api/v2/repositories/open":
            assert any(rx.fullmatch(sample) for rx in write_regexes), sample

    bundles_params = {
        p["name"]: p for p in paths["/api/v2/repositories/{repository_id}/bundles"]["get"]["parameters"]
    }
    assert bundles_params["prd_id"]["schema"]["maxLength"] == 128
    assert bundles_params["after_bundle_id"]["schema"]["maxLength"] == 128

    assert "text/event-stream" in paths["/api/v2/events"]["get"]["responses"]["200"]["content"]
    for path_str, operations in paths.items():
        if "post" in operations:
            assert operations["post"].get("security") == [{"AnvilCsrfHeader": []}], path_str
            assert "405" in operations["post"]["responses"]
            assert "text/html" in operations["post"]["responses"]["405"]["content"]
            assert "text/html" in operations["post"]["responses"]["413"]["content"]

    refs = _collect_refs(spec)
    assert refs
    for ref in refs:
        assert ref.startswith("#/components/schemas/"), f"Unexpected ref target: {ref}"
        schema_name = ref.removeprefix("#/components/schemas/")
        assert schema_name in schemas, f"Dangling $ref: {ref}"


def test_runtime_payloads_conform_to_openapi_schemas(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ANVIL_STATE_LAYOUT", raising=False)
    monkeypatch.delenv("ANVIL_ROOT", raising=False)
    monkeypatch.delenv("ANVIL_PRD", raising=False)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    subprocess.run(["git", "-C", str(repo_root), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_root), "config", "user.email", "test@example.test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_root), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    (repo_root / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_root), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_root), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    monkeypatch.chdir(repo_root)
    runner = CliRunner()
    init_res = runner.invoke(app, ["init"])
    assert init_res.exit_code == 0, init_res.output
    state_dir = _resolve_state_dir(repo_root)
    prd_path = state_dir / "prd.md"
    prd_path.write_text(
        "# Demo\n\n## Summary\nDemo [NEEDS DECISION: Choose mode].\n\n"
        "## Goals\n- Test contract.\n\n## Requirements\n- R001: Contract check.\n\n"
        "## Open Questions\nNone identified.\n\n"
        "## Features\n\n### F001: Core\n**Requirements:** R001\nCore.\n\n"
        "## Tasks\n\n### T001: Sample Task\n**Feature:** F001\nSample.\n\n"
        "**Acceptance criteria:**\n- Valid schema\n\n**Verification:**\n- `pytest -q`\n\n"
        "### T002: Bundled Task\n**Feature:** F001\nBundle member.\n\n"
        "**Acceptance criteria:**\n- Bundle works\n\n**Verification:**\n- `pytest -q`\n",
        encoding="utf-8",
    )
    for args in (
        ["prd", "parse", "--file", str(prd_path), "--json"],
        ["prd", "review"],
        ["prd", "review", "--approve"],
        ["plan", "--no-llm", "--json"],
        ["review", "tasks", "--prd", "default", "--json"],
        ["bundle", "create", "B001", "T002", "--prd", "default", "--actor", "human", "--json"],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"

    # Stub only external runtime capability probe so metadata preview/confirm runs in-process over HTTP.
    monkeypatch.setattr(
        anvil_execution,
        "read_execution_capabilities",
        lambda _: {"registration_sha256": "a" * 64},
    )
    monkeypatch.setattr(
        anvil_execution,
        "refresh_execution_capabilities",
        lambda *_args, **_kwargs: {"run_id": "b" * 32},
    )

    config_path = tmp_path / "config" / "web.json"
    entry = enroll_repository(config_path, repo_root).model_copy(
        update={
            "reader_argv": [sys.executable, "-I", "-m", "anvil.cli", "project", "snapshot", "--json"],
        }
    )
    web.save_config(config_path, web.WebConfig(repositories=[entry]))
    repo_id = entry.id

    spec = json.loads(_OPENAPI_PATH.read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]
    confirm_task_schema = spec["paths"][
        "/api/v2/repositories/{repository_id}/tasks/{prd_id}/{task_id}/confirm"
    ]["post"]["responses"]["200"]["content"]["application/json"]["schema"]

    with _running_v2_server(config_path) as server:
        # 1. Live GET endpoints
        st, hosts_payload = _http_request(server, "GET", "/api/v2/hosts")
        assert st == 200
        _validate_against_schema(
            hosts_payload, schemas["HostDirectoryResponseV2"], schemas, path="hosts"
        )

        st, catalog = _http_request(server, "GET", "/api/v2/catalog")
        assert st == 200
        _validate_against_schema(catalog, schemas["CatalogResponseV2"], schemas, path="catalog")
        csrf_token = catalog["csrf_token"]
        assert isinstance(csrf_token, str) and csrf_token

        for path, schema_name in (
            ("/api/v2/inbox", "InboxResponseV2"),
            ("/api/v2/host", "HostDiagnosticsResponseV2"),
            (f"/api/v2/repositories/{repo_id}/snapshot", "RepositorySnapshotResponseV2"),
            (f"/api/v2/repositories/{repo_id}/conflicts", "ConflictsResponseV2"),
            (
                f"/api/v2/repositories/{repo_id}/tasks/default/T001/inspection",
                "TaskInspectionResponseV2",
            ),
            (
                f"/api/v2/repositories/{repo_id}/tasks/default/T001/merge-check",
                "MergeCheckResponseV2",
            ),
            (f"/api/v2/repositories/{repo_id}/prds/default", "PrdDocumentResponseV2"),
            (f"/api/v2/repositories/{repo_id}/bundles", "BundlesResponseV2"),
        ):
            st, body = _http_request(server, "GET", path)
            assert st == 200, (path, body)
            _validate_against_schema(body, schemas[schema_name], schemas, path=schema_name)

        # 2. Live GET unquote + colon rejection parity -> ApiV2ErrorEnvelope
        for invalid_get in (
            f"/api/v2/repositories/{repo_id}/prds/foo:bar",
            f"/api/v2/repositories/{repo_id}/prds/foo%3Abar",
            f"/api/v2/repositories/{repo_id}/tasks/default/other%3AT001/inspection",
        ):
            st, err_body = _http_request(server, "GET", invalid_get)
            assert st == 400, (invalid_get, err_body)
            assert err_body["error"]["code"] == "invalid_identifier"
            _validate_against_schema(
                err_body, schemas["ApiV2ErrorEnvelope"], schemas, path=invalid_get
            )

        # 3. Live FrontierTracker snapshot -> FrontierEventV2
        frontier_event = api_sse.FrontierTracker(config_path).snapshot().model_dump(mode="json")
        _validate_against_schema(
            frontier_event, schemas["FrontierEventV2"], schemas, path="FrontierEventV2"
        )

        def get_task_version() -> str:
            status_snap, snap = _http_request(
                server, "GET", f"/api/v2/repositories/{repo_id}/snapshot"
            )
            assert status_snap == 200, snap
            return snap["workflow"]["versions"]["default:T001"]

        task_version = get_task_version()

        # 4. Live task lock (claim) + lifecycle transition (reject) -> TaskLockOutcomeV2 & ActionOutcomeV2
        st, prev_claim = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/T001/preview",
            body={"action": "claim", "task_version": task_version},
            csrf_token=csrf_token,
        )
        assert st == 200, prev_claim
        _validate_against_schema(
            prev_claim, schemas["PreviewResponseV2"], schemas, path="PreviewResponseV2"
        )
        st, out_claim = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/T001/confirm",
            body={"preview_id": prev_claim["preview_id"], "confirmed": True},
            csrf_token=csrf_token,
        )
        assert st == 200, out_claim
        _validate_against_schema(out_claim, schemas["TaskLockOutcomeV2"], schemas, path="Lock")
        _validate_against_schema(out_claim, confirm_task_schema, schemas, path="confirmTaskOneOf")

        # 4b. Live claim/renew preview/confirm + snapshot/inspection claim_telemetry
        st, prev_renew = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/T001/claim/renew/preview",
            body={"claim_id": out_claim["claim_id"]},
            csrf_token=csrf_token,
        )
        assert st == 200, prev_renew
        _validate_against_schema(prev_renew, schemas["PreviewResponseV2"], schemas, path="RenewPrev")
        st, out_renew = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/T001/claim/renew/confirm",
            body={"preview_id": prev_renew["preview_id"], "confirmed": True},
            csrf_token=csrf_token,
        )
        assert st == 200, out_renew
        _validate_against_schema(
            out_renew, schemas["ClaimRenewOutcomeV2"], schemas, path="ClaimRenewOutcomeV2"
        )
        st, snap_after_claim = _http_request(
            server, "GET", f"/api/v2/repositories/{repo_id}/snapshot"
        )
        assert st == 200
        _validate_against_schema(
            snap_after_claim,
            schemas["RepositorySnapshotResponseV2"],
            schemas,
            path="SnapshotWithTelemetry",
        )
        assert "default:T001" in snap_after_claim["claim_telemetry"]

        # 4c. Live prds/create preview/confirm -> PrdDocumentResponseV2
        st, prev_prd_create = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/preview",
            body={"prd_id": "contract-new", "title": "Contract Created PRD"},
            csrf_token=csrf_token,
        )
        assert st == 200, prev_prd_create
        _validate_against_schema(
            prev_prd_create, schemas["PreviewResponseV2"], schemas, path="PrdCreatePrev"
        )
        st, out_prd_create = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/confirm",
            body={"preview_id": prev_prd_create["preview_id"], "confirmed": True},
            csrf_token=csrf_token,
        )
        assert st == 200, out_prd_create
        _validate_against_schema(
            out_prd_create, schemas["PrdDocumentResponseV2"], schemas, path="PrdCreateDoc"
        )

        commit_sha = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        evidence_out = tmp_path / "evidence.txt"
        evidence_out.write_text("verified ok\n", encoding="utf-8")
        sub_res = runner.invoke(
            app,
            [
                "submit",
                "T001",
                "--actor",
                "human",
                "--commands",
                "pytest -q",
                "--files-changed",
                "README.md",
                "--commit-sha",
                commit_sha,
                "--output-file",
                str(evidence_out),
                "--json",
            ],
        )
        assert sub_res.exit_code == 0, sub_res.output

        submitted_version = get_task_version()

        st, prev_reject = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/T001/preview",
            body={"action": "reject", "task_version": submitted_version},
            csrf_token=csrf_token,
        )
        assert st == 200, prev_reject
        _validate_against_schema(
            prev_reject, schemas["PreviewResponseV2"], schemas, path="RejectPrev"
        )
        st, out_reject = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/T001/confirm",
            body={
                "preview_id": prev_reject["preview_id"],
                "confirmed": True,
                "reason": "Needs additional check",
            },
            csrf_token=csrf_token,
        )
        assert st == 200, out_reject
        _validate_against_schema(out_reject, schemas["ActionOutcomeV2"], schemas, path="Action")
        _validate_against_schema(out_reject, confirm_task_schema, schemas, path="confirmTaskOneOf")

        # 5. Live bundle claim preview/confirm -> BundleClaimOutcomeV2
        st, prev_bundle = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/B001/claim/preview",
            body={},
            csrf_token=csrf_token,
        )
        assert st == 200, prev_bundle
        _validate_against_schema(prev_bundle, schemas["PreviewResponseV2"], schemas, path="BundlePrev")
        st, out_bundle = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/B001/claim/confirm",
            body={"preview_id": prev_bundle["preview_id"], "confirmed": True},
            csrf_token=csrf_token,
        )
        assert st == 200, out_bundle
        _validate_against_schema(
            out_bundle, schemas["BundleClaimOutcomeV2"], schemas, path="BundleClaimOutcomeV2"
        )

        # 6. Live execution metadata preview/confirm -> ExecutionPreviewResponseV2 + ExecutionStatusResponseV2
        # Route only external metadata worker execution in-process so real writes.py + web_actions.execution_action run.
        def _in_process_metadata_worker(
            worker_repo: web.Repository,
            *,
            mutation: bool = False,
            stdin_bytes: bytes | None = None,
        ) -> str:
            payload = json.loads((stdin_bytes or b"{}").decode("utf-8"))
            operation = worker_repo.reader_argv[4]
            res_data = web_actions.execution_action(
                entry, payload["actor"], operation, payload.get("request")
            )
            return json.dumps({"ok": True, "data": res_data})

        monkeypatch.setattr(web, "_reader_output", _in_process_metadata_worker)
        st, prev_meta = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/execution/metadata/preview",
            body={},
            csrf_token=csrf_token,
        )
        assert st == 200, prev_meta
        _validate_against_schema(
            prev_meta,
            schemas["ExecutionPreviewResponseV2"],
            schemas,
            path="ExecutionPreviewResponseV2",
        )
        st, out_meta = _http_request(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/execution/metadata/confirm",
            body={"preview_id": prev_meta["preview_id"], "confirmed": True},
            csrf_token=csrf_token,
        )
        assert st == 202, out_meta
        _validate_against_schema(
            out_meta,
            schemas["ExecutionStatusResponseV2"],
            schemas,
            path="ExecutionStatusResponseV2",
        )

        # 7. Live /api/v2/settings, /api/v2/harnesses, and /api/v2/settings/{preview,confirm}
        contract_global_cfg = tmp_path / "contract-global.yaml"
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(contract_global_cfg))
        st, settings_get = _http_request(server, "GET", "/api/v2/settings")
        assert st == 200, settings_get
        _validate_against_schema(
            settings_get, schemas["GlobalSettingsResponseV2"], schemas, path="SettingsGET"
        )
        st, harnesses_get = _http_request(server, "GET", "/api/v2/harnesses")
        assert st == 200, harnesses_get
        _validate_against_schema(
            harnesses_get, schemas["HarnessesResponseV2"], schemas, path="HarnessesGET"
        )
        st, prev_set = _http_request(
            server,
            "POST",
            "/api/v2/settings/preview",
            body={
                "llm_provider": "agy",
                "llm_model": "gemini-3-pro",
                "expected_config_digest": settings_get["config_digest"],
            },
            csrf_token=csrf_token,
        )
        assert st == 200, prev_set
        _validate_against_schema(
            prev_set, schemas["SettingsPreviewResponseV2"], schemas, path="SettingsPreview"
        )
        st, out_set = _http_request(
            server,
            "POST",
            "/api/v2/settings/confirm",
            body={"preview_id": prev_set["preview_id"], "confirmed": True},
            csrf_token=csrf_token,
        )
        assert st == 200, out_set
        _validate_against_schema(
            out_set, schemas["SettingsUpdateOutcomeV2"], schemas, path="SettingsOutcome"
        )

    # Confirm strict additionalProperties enforcement catches schema drift immediately.
    try:
        _validate_against_schema(
            {"ok": True, "bundle_id": "B001", "claim_id": "unexpected"},
            schemas["BundleClaimOutcomeV2"],
            schemas,
        )
    except AssertionError:
        pass
    else:
        raise AssertionError("BundleClaimOutcomeV2 failed to reject unexpected claim_id field")


def test_design_tokens_contract_and_wcag_aa_contrast() -> None:
    assert _TOKENS_PATH.is_file(), f"Missing committed tokens at {_TOKENS_PATH}"
    raw_text = _TOKENS_PATH.read_text(encoding="utf-8")
    assert "localhost" not in raw_text.lower()
    assert str(Path.home()) not in raw_text

    tokens = json.loads(raw_text)
    assert tokens["schema_version"] == "1.0"
    assert tokens["default_dark_theme"] == "forge_dark"
    assert tokens["default_light_theme"] == "drafting_table"

    layout = tokens["layout_px"]
    assert layout["rail_width"] == 224
    assert layout["left_pane_min_width"] == 320
    assert layout["right_pane_min_width"] == 360
    assert layout["titlebar_height"] == 42

    spacing = tokens["spacing_px"]
    assert list(spacing.keys()) == ["xs", "sm", "md", "lg", "xl", "2xl"]
    assert all(isinstance(v, int) and v > 0 for v in spacing.values())

    typography = tokens["typography_px"]
    assert list(typography.keys()) == ["xs", "sm", "base", "md", "lg", "xl"]
    assert min(typography.values()) >= 12

    themes = tokens["themes"]
    assert set(themes.keys()) == {"forge_dark", "drafting_table"}
    forge = themes["forge_dark"]
    drafting = themes["drafting_table"]
    assert forge["appearance"] == "dark"
    assert drafting["appearance"] == "light"
    assert forge["radius_px"] == 6
    assert drafting["radius_px"] == 7
    assert set(forge["colors"].keys()) == set(drafting["colors"].keys())
    assert "status_pass_fg" in forge["colors"]
    assert set(forge["fonts"].keys()) == {"sans", "heading", "mono"}
    assert set(drafting["fonts"].keys()) == {"sans", "heading", "mono"}
    assert set(forge["shadows"].keys()) == {"card", "modal"}
    assert set(drafting["shadows"].keys()) == {"card", "modal"}

    for theme_id, theme in themes.items():
        assert all(isinstance(v, str) and v.strip() for v in theme["fonts"].values())
        assert all(isinstance(v, str) and v.strip() for v in theme["shadows"].values())
        colors = theme["colors"]
        for token_name, spec in colors.items():
            hex_val = spec["hex"]
            alpha = spec["alpha"]
            css = spec["css"]
            u32 = spec["rgba_u32"]
            assert re.fullmatch(r"#[0-9a-f]{6}", hex_val), (theme_id, token_name, hex_val)
            assert 0.0 <= alpha <= 1.0
            assert re.fullmatch(r"0x[0-9a-f]{8}", u32), (theme_id, token_name, u32)
            r = int(hex_val[1:3], 16)
            g = int(hex_val[3:5], 16)
            b = int(hex_val[5:7], 16)
            expected_u32 = f"0x{r:02x}{g:02x}{b:02x}{round(alpha * 255):02x}"
            assert u32 == expected_u32, (theme_id, token_name, u32, expected_u32)
            if alpha == 1.0:
                assert css == hex_val
            else:
                expected_css = f"rgba({r}, {g}, {b}, {alpha})"
                assert css == expected_css, (theme_id, token_name, css, expected_css)

        for bg_key in (
            "bg_app",
            "bg_rail",
            "bg_pane",
            "bg_card",
            "bg_elevated",
            "bg_hover",
            "bg_input",
        ):
            bg_hex = colors[bg_key]["hex"]
            for fg_key in (
                "ink_primary",
                "ink_secondary",
                "ink_muted",
                "status_pass",
                "status_warn",
                "status_danger",
                "status_review",
                "status_active",
                "diff_add_ink",
                "diff_del_ink",
            ):
                ratio = _contrast_ratio(colors[fg_key]["hex"], bg_hex)
                assert ratio >= 4.5, (
                    f"{theme_id}: {fg_key} on {bg_key} contrast {ratio:.2f} < 4.5"
                )
        for bg_key in ("bg_pane", "bg_card"):
            bg_hex = colors[bg_key]["hex"]
            for fg_key, tint_key in (
                ("accent", "accent_soft"),
                ("status_pass", "status_pass_bg"),
                ("status_warn", "status_warn_bg"),
                ("status_danger", "status_danger_bg"),
                ("status_review", "status_review_bg"),
                ("status_active", "status_active_bg"),
                ("diff_add_ink", "diff_add_bg"),
                ("diff_del_ink", "diff_del_bg"),
            ):
                blended_bg = _blend_over(
                    colors[tint_key]["hex"], colors[tint_key]["alpha"], bg_hex
                )
                ratio = _contrast_ratio(colors[fg_key]["hex"], blended_bg)
                assert ratio >= 4.5, (
                    f"{theme_id}: {fg_key} on {tint_key}@{bg_key} ({blended_bg}) "
                    f"contrast {ratio:.2f} < 4.5"
                )
        for bg_key in ("bg_app", "bg_rail", "bg_pane", "bg_card"):
            ratio = _contrast_ratio(colors["accent"]["hex"], colors[bg_key]["hex"])
            assert ratio >= 4.5, f"{theme_id}: accent on {bg_key} contrast {ratio:.2f} < 4.5"
        accent_btn_ratio = _contrast_ratio(colors["accent_fg"]["hex"], colors["accent"]["hex"])
        assert accent_btn_ratio >= 4.5, f"{theme_id}: accent_fg on accent {accent_btn_ratio:.2f}"
        pass_btn_ratio = _contrast_ratio(
            colors["status_pass_fg"]["hex"], colors["status_pass"]["hex"]
        )
        assert pass_btn_ratio >= 4.5, (
            f"{theme_id}: status_pass_fg on status_pass {pass_btn_ratio:.2f}"
        )
