"""Contract drift tests for OpenAPI 3.1.0 API v2 spec and shared design tokens."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import anvil.api.schema_export as schema_export
import anvil.api.server as api_server
import anvil.api.writes as api_writes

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
    committed = _OPENAPI_PATH.read_text(encoding="utf-8")
    assert committed == rendered_first
    assert schema_export.main(["--check", str(_OPENAPI_PATH)]) == 0

    drifted = tmp_path / "drifted.json"
    drifted.write_text('{"openapi": "0.0.0"}\n', encoding="utf-8")
    assert schema_export.main(["--check", str(drifted)]) == 1

    exported = tmp_path / "exported.json"
    assert schema_export.main(["--output", str(exported)]) == 0
    assert exported.read_text(encoding="utf-8") == committed


def test_openapi_covers_all_v2_routes_and_resolves_all_refs() -> None:
    spec = json.loads(_OPENAPI_PATH.read_text(encoding="utf-8"))
    assert spec["openapi"] == "3.1.0"
    assert spec["servers"] == [
        {
            "url": "http://127.0.0.1:4193",
            "description": "Local Anvil loopback workbench daemon",
        }
    ]
    raw_text = _OPENAPI_PATH.read_text(encoding="utf-8")
    assert "localhost" not in raw_text.lower()
    assert str(Path.home()) not in raw_text

    paths = spec["paths"]
    schemas = spec["components"]["schemas"]
    assert "AnvilCsrfHeader" in spec["components"]["securitySchemes"]

    # Every route pattern implemented in api/server.py and api/writes.py must appear in paths.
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

    # Verify CSRF security header on POST and SSE media type on /events.
    assert "text/event-stream" in paths["/api/v2/events"]["get"]["responses"]["200"]["content"]
    for path_str, operations in paths.items():
        if "post" in operations:
            assert operations["post"].get("security") == [{"AnvilCsrfHeader": []}], path_str

    # Every $ref in the specification must resolve inside #/components/schemas/.
    refs = _collect_refs(spec)
    assert refs
    for ref in refs:
        assert ref.startswith("#/components/schemas/"), f"Unexpected ref target: {ref}"
        schema_name = ref.removeprefix("#/components/schemas/")
        assert schema_name in schemas, f"Dangling $ref: {ref}"


def test_design_tokens_contract_and_wcag_aa_contrast() -> None:
    assert _TOKENS_PATH.is_file(), f"Missing committed tokens at {_TOKENS_PATH}"
    raw_text = _TOKENS_PATH.read_text(encoding="utf-8")
    assert "localhost" not in raw_text.lower()
    assert str(Path.home()) not in raw_text

    tokens = json.loads(raw_text)
    assert tokens["schema_version"] == "1.0"
    assert tokens["default_dark_theme"] == "forge_dark"
    assert tokens["default_light_theme"] == "drafting_table"

    themes = tokens["themes"]
    assert set(themes.keys()) == {"forge_dark", "drafting_table"}
    forge = themes["forge_dark"]
    drafting = themes["drafting_table"]
    assert forge["appearance"] == "dark"
    assert drafting["appearance"] == "light"
    assert set(forge["colors"].keys()) == set(drafting["colors"].keys())
    assert set(forge["fonts"].keys()) == {"sans", "heading", "mono"}
    assert set(drafting["fonts"].keys()) == {"sans", "heading", "mono"}
    assert set(forge["shadows"].keys()) == {"card", "modal"}
    assert set(drafting["shadows"].keys()) == {"card", "modal"}

    for theme_id, theme in themes.items():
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
                assert css.startswith("rgba(")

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
        accent_surface_ratio = _contrast_ratio(colors["accent"]["hex"], colors["bg_card"]["hex"])
        assert accent_surface_ratio >= 4.5, (
            f"{theme_id}: accent on bg_card {accent_surface_ratio:.2f}"
        )
