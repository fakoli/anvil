"""Contract drift and conformance tests for OpenAPI 3.1.0 API v2 spec and shared design tokens."""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

import anvil.api.schema_export as schema_export
import anvil.api.server as api_server
import anvil.api.writes as api_writes
from anvil.api.models import FrontierEventV2, FrontierRepoStateV2
from anvil.api.reads import (
    build_bundles,
    build_catalog,
    build_inbox,
    build_prd_document,
    build_repository_snapshot,
    build_task_inspection,
)
from anvil.cli import app
from anvil.cli._helpers import _resolve_state_dir
from anvil.web import WebConfig, enroll_repository, load_config
from typer.testing import CliRunner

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
            errors: list[str] = []
            for option in schema[combinator]:
                try:
                    _validate_against_schema(instance, option, schemas, path=path)
                    return
                except AssertionError as exc:
                    errors.append(str(exc))
            raise AssertionError(f"{path}: failed {combinator}: {errors}")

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
    elif expected_type == "number":
        assert isinstance(instance, (int, float)) and not isinstance(instance, bool), path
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
    get_samples = [
        "/api/v2/catalog",
        "/api/v2/inbox",
        "/api/v2/events",
        f"/api/v2/repositories/{sample_repo}/snapshot",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/inspection",
        f"/api/v2/repositories/{sample_repo}/prds/default",
        f"/api/v2/repositories/{sample_repo}/bundles",
    ]
    post_samples = [
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/revise",
        f"/api/v2/repositories/{sample_repo}/prds/default/revise",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/preview",
        f"/api/v2/repositories/{sample_repo}/tasks/default/T001/confirm",
        f"/api/v2/repositories/{sample_repo}/prds/default/actions/preview",
        f"/api/v2/repositories/{sample_repo}/prds/default/actions/confirm",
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
        api_server._TASK_INSPECTION_RE,
        api_server._PRD_DOC_RE,
        api_server._BUNDLES_RE,
    )
    write_regexes = (
        api_writes._TASK_REVISE_RE,
        api_writes._PRD_REVISE_RE,
        api_writes._TASK_ACTION_RE,
        api_writes._PRD_ACTION_RE,
        api_writes._BUNDLE_CLAIM_RE,
        api_writes._EXECUTION_RE,
        api_writes._EXECUTION_META_RE,
    )

    for sample in get_samples:
        assert any(rx.fullmatch(sample) for rx in declared_gets), f"Missing GET path: {sample}"
        if sample not in {"/api/v2/catalog", "/api/v2/inbox", "/api/v2/events"}:
            assert any(rx.fullmatch(sample) for rx in server_regexes), sample

    for sample in post_samples:
        assert any(rx.fullmatch(sample) for rx in declared_posts), f"Missing POST path: {sample}"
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
        "**Acceptance criteria:**\n- Valid schema\n\n**Verification:**\n- `pytest -q`\n",
        encoding="utf-8",
    )
    for args in (
        ["prd", "parse", "--file", str(prd_path), "--json"],
        ["prd", "review"],
        ["prd", "review", "--approve"],
        ["plan", "--no-llm", "--json"],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"

    config_path = tmp_path / "config" / "web.json"
    entry = enroll_repository(config_path, repo_root)
    config = load_config(config_path)

    spec = json.loads(_OPENAPI_PATH.read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]

    samples: list[tuple[str, dict[str, Any]]] = [
        (
            "CatalogResponseV2",
            build_catalog(config, allow_writes=True, csrf_token="tok_ascii_123").model_dump(
                mode="json"
            ),
        ),
        ("InboxResponseV2", build_inbox(config).model_dump(mode="json")),
        (
            "RepositorySnapshotResponseV2",
            build_repository_snapshot(entry, allow_writes=True).model_dump(mode="json"),
        ),
        (
            "TaskInspectionResponseV2",
            build_task_inspection(entry, "default", "T001", allow_writes=True).model_dump(
                mode="json"
            ),
        ),
        ("PrdDocumentResponseV2", build_prd_document(entry, "default").model_dump(mode="json")),
        ("BundlesResponseV2", build_bundles(entry).model_dump(mode="json")),
        (
            "FrontierEventV2",
            FrontierEventV2(
                observed_at="2026-12-07T14:00:00Z",
                repositories=[
                    FrontierRepoStateV2(
                        repository_id=entry.id,
                        available=True,
                        event_count=1,
                        frontier_sha256="a" * 64,
                        size_bytes=128,
                    )
                ],
            ).model_dump(mode="json"),
        ),
        (
            "BundleClaimOutcomeV2",
            {"ok": True, "bundle_id": "B001"},
        ),
        (
            "ExecutionPreviewResponseV2",
            {
                "operation": "run",
                "title": "Run task execution",
                "details": ["Task: default:T001"],
                "requires_confirmation": True,
                "options": {},
                "preview_id": secrets.token_urlsafe(32),
                "inspection_id": secrets.token_urlsafe(32),
            },
        ),
        (
            "ExecutionStatusResponseV2",
            {
                "operation": "run",
                "state": "dispatched",
                "dispatch_state": "consumed",
                "run_id": "a" * 32,
                "task_id": "default:T001",
                "acceptance": "not_granted",
                "local_children_stopped": False,
                "continuation": {"state": "unavailable", "prior_run_id": None, "reason": "none"},
                "inspection_id": secrets.token_urlsafe(32),
            },
        ),
        (
            "ApiV2ErrorEnvelope",
            {"ok": False, "error": {"code": "invalid_identifier", "message": "Invalid task_id."}},
        ),
    ]
    assert len(config.repositories) == 1
    for schema_name, payload in samples:
        _validate_against_schema(payload, schemas[schema_name], schemas, path=schema_name)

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

        for bg_key in ("bg_pane", "bg_card"):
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
        accent_btn_ratio = _contrast_ratio(colors["accent_fg"]["hex"], colors["accent"]["hex"])
        assert accent_btn_ratio >= 4.5, f"{theme_id}: accent_fg on accent {accent_btn_ratio:.2f}"
        pass_btn_ratio = _contrast_ratio(
            colors["status_pass_fg"]["hex"], colors["status_pass"]["hex"]
        )
        assert pass_btn_ratio >= 4.5, (
            f"{theme_id}: status_pass_fg on status_pass {pass_btn_ratio:.2f}"
        )
        accent_surface_ratio = _contrast_ratio(colors["accent"]["hex"], colors["bg_card"]["hex"])
        assert accent_surface_ratio >= 4.5, (
            f"{theme_id}: accent on bg_card {accent_surface_ratio:.2f}"
        )
