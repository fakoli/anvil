"""Tests for remote host configuration, host directory endpoint, and same-origin proxy."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

import anvil.web as web
from anvil.cli import app
from anvil.cli._helpers import _resolve_state_dir
from anvil.clock import FrozenClock
from tests.test_api_v2_reads import _ingest_prd, _init_git_repo, _new_backend, _seed_project


def _request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | bytes | None = None,
) -> tuple[int, dict[str, str], Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        req_headers = {"Host": f"127.0.0.1:{port}"}
        if headers:
            req_headers.update(headers)
        encoded: bytes | None = None
        if isinstance(body, bytes):
            encoded = body
        elif body is not None:
            encoded = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        if encoded is not None:
            req_headers["Content-Length"] = str(len(encoded))
        conn.request(method, path, body=encoded, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        try:
            payload: Any = json.loads(raw.decode("utf-8"))
        except ValueError:
            payload = raw.decode("utf-8", errors="replace")
        return resp.status, resp_headers, payload
    finally:
        conn.close()


@contextmanager
def _running_server(server: web.WebHTTPServer) -> Iterator[web.WebHTTPServer]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _seed_single_repo_config(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    project_id: str,
    label: str,
    task_title: str,
) -> tuple[Path, web.Repository]:
    repo_root = tmp_path / name
    _init_git_repo(repo_root)
    state_dir = _resolve_state_dir(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    backend = _new_backend(state_dir, repo_root, FrozenClock(datetime(2026, 12, 7, 12, 0, tzinfo=UTC)))
    _seed_project(backend, project_id, label)
    backend.close()

    prd_md = f"""# Project: {label}

## Summary
Test repository for {label}.

## Goals
- Verify multi-host gateway proxy.

## Requirements
- R001: Deliver {task_title}.

## Features
### F001: Core Feature
**Requirements:** R001

## Tasks
### T001: {task_title}
**Feature:** F001
**Priority:** high
**Likely files:** README.md

Task body for {task_title}.

**Acceptance criteria:**
- Works cleanly

**Verification:**
- `true`
"""
    _ingest_prd(repo_root, state_dir, prd_id="default", title=label, markdown=prd_md, monkeypatch=monkeypatch)

    runner = CliRunner()
    assert runner.invoke(app, ["review", "tasks", "--prd", "default"], catch_exceptions=False).exit_code == 0

    import sys

    cfg_path = tmp_path / f"{name}-web-config.json"
    reader_argv = [sys.executable, "-I", "-m", "anvil.cli", "project", "snapshot", "--json"]
    repo = web.enroll_repository(cfg_path, repo_root, label=label, reader_argv=reader_argv)
    return cfg_path, repo


def test_remote_host_validation_and_reserved_ids() -> None:
    h1 = web.RemoteHost(id="companion-node", label="Companion Node", base_url="https://companion.example.test:8452")
    assert h1.base_url == "https://companion.example.test:8452"
    h2 = web.RemoteHost(id="loopback-2", label="  Local Helper  ", base_url="http://127.0.0.1:8799")
    assert h2.label == "Local Helper"
    h3 = web.RemoteHost(
        id="caps-host",
        label="Caps Host",
        base_url="https://Node.Example.Test:8452",
    )
    assert h3.base_url == "https://node.example.test:8452"

    cfg = web.WebConfig(remote_hosts=[h1, h2])
    assert [h.id for h in cfg.remote_hosts] == ["companion-node", "loopback-2"]

    for reserved in ("local", "local-controller"):
        with pytest.raises(ValidationError):
            web.RemoteHost(id=reserved, label="Bad", base_url="https://node.example.test")

    for bad_id in ("", "BadCaps", "-leading", "trailing-", "a/b", "a..b"):
        with pytest.raises(ValidationError):
            web.RemoteHost(id=bad_id, label="Bad", base_url="https://node.example.test")

    for bad_url in (
        "",
        "http://localhost:8780",
        "https://localhost:8780",
        "https://localhost.:8452",
        "https://sub.localhost.:8452",
        "http://0.0.0.0:8780",
        "http://192.168.1.10:8780",
        "http://companion.example.test:8780",
        "https://user:pass@companion.example.test:8452",
        "https://companion.example.test:8452/",
        "https://companion.example.test:8452/hosts/x",
        "https://companion.example.test:8452?token=1",
        "https://companion.example.test:8452#frag",
        "https://companion.example.test:0",
        "ftp://companion.example.test",
        "https://companion.example.test\\@evil.example.test",
    ):
        with pytest.raises(ValidationError):
            web.RemoteHost(id="node-a", label="Node A", base_url=bad_url)

    with pytest.raises(ValidationError):
        web.WebConfig(
            remote_hosts=[
                web.RemoteHost(id="dup", label="One", base_url="https://one.example.test"),
                web.RemoteHost(id="dup", label="Two", base_url="https://two.example.test"),
            ]
        )
    with pytest.raises(ValidationError):
        web.WebConfig(
            remote_hosts=[
                web.RemoteHost(id="one", label="One", base_url="https://same.example.test"),
                web.RemoteHost(id="two", label="Two", base_url="https://same.example.test"),
            ]
        )


def test_cli_remote_host_management_and_enroll_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ANVIL_STATE_LAYOUT", raising=False)
    monkeypatch.delenv("ANVIL_ROOT", raising=False)
    monkeypatch.delenv("ANVIL_PRD", raising=False)
    cfg_path = tmp_path / "web" / "config.json"
    runner = CliRunner()

    res_add = runner.invoke(
        app,
        [
            "web",
            "--config",
            str(cfg_path),
            "host-add",
            "companion-node",
            "https://companion.example.test:8452/",
            "--label",
            "Companion Node",
            "--json",
        ],
        catch_exceptions=False,
    )
    assert res_add.exit_code == 0, res_add.stdout
    add_data = json.loads(res_add.stdout)
    assert add_data["data"]["remote_host"]["base_url"] == "https://companion.example.test:8452"

    # Enrolling a repository preserves configured remote_hosts.
    repo_root = tmp_path / "sample-repo"
    _init_git_repo(repo_root)
    state_dir = _resolve_state_dir(repo_root)
    state_dir.mkdir(parents=True, exist_ok=True)
    backend = _new_backend(state_dir, repo_root, FrozenClock(datetime(2026, 12, 7, 12, 0, tzinfo=UTC)))
    _seed_project(backend, "sample-proj", "Sample")
    backend.close()
    monkeypatch.chdir(repo_root)
    web.enroll_repository(cfg_path, repo_root, label="Sample")

    res_list = runner.invoke(
        app,
        ["web", "--config", str(cfg_path), "host-list", "--json"],
        catch_exceptions=False,
    )
    assert res_list.exit_code == 0
    list_data = json.loads(res_list.stdout)
    assert len(list_data["data"]["remote_hosts"]) == 1
    assert list_data["data"]["remote_hosts"][0]["id"] == "companion-node"

    res_rm = runner.invoke(
        app,
        ["web", "--config", str(cfg_path), "host-remove", "companion-node", "--json"],
        catch_exceptions=False,
    )
    assert res_rm.exit_code == 0
    assert web.load_config(cfg_path).remote_hosts == []


def test_two_server_proxy_get_post_sse_and_security_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ANVIL_STATE_LAYOUT", raising=False)
    monkeypatch.delenv("ANVIL_ROOT", raising=False)
    monkeypatch.delenv("ANVIL_PRD", raising=False)
    cfg_a, repo_a = _seed_single_repo_config(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        name="host-a",
        project_id="proj-a",
        label="Host A Alpha",
        task_title="Gateway Local Task",
    )
    cfg_b, repo_b = _seed_single_repo_config(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        name="host-b",
        project_id="proj-b",
        label="Host B Gamma",
        task_title="Remote Fleet Task",
    )

    remote_server = web.make_server(
        cfg_b, port=0, allow_writes=True, actor="remote-op", sse_poll_interval=0.1
    )
    with _running_server(remote_server):
        remote_url = f"http://127.0.0.1:{remote_server.server_port}"
        loaded_a = web.load_config(cfg_a)
        loaded_a.remote_hosts = [
            web.RemoteHost(id="fleet-b", label="Fleet Host B", base_url=remote_url),
        ]
        web.save_config(cfg_a, loaded_a)

        gateway = web.make_server(
            cfg_a, port=0, allow_writes=True, actor="gateway-op", sse_poll_interval=0.1
        )
        gateway_ro = web.make_server(
            cfg_a, port=0, allow_writes=False, sse_poll_interval=0.1
        )
        with _running_server(gateway), _running_server(gateway_ro):
            gw_port = gateway.server_port
            gw_origin = f"http://127.0.0.1:{gw_port}"

            # 1. Host directory omits raw base_url and returns proxy_path
            st, _, dir_payload = _request(gw_port, "GET", "/api/v2/hosts")
            assert st == 200
            assert dir_payload["schema_id"] == "anvil.api.v2.hosts"
            assert dir_payload["remote_hosts"] == [
                {"id": "fleet-b", "label": "Fleet Host B", "proxy_path": "/hosts/fleet-b"}
            ]
            assert remote_url not in json.dumps(dir_payload)

            # 2. Local catalog vs proxied remote catalog
            st, _, gw_cat = _request(gw_port, "GET", "/api/v2/catalog")
            assert st == 200
            assert [r["label"] for r in gw_cat["repositories"]] == ["Host A Alpha"]

            st, _, rem_cat = _request(gw_port, "GET", "/hosts/fleet-b/api/v2/catalog")
            assert st == 200
            assert [r["label"] for r in rem_cat["repositories"]] == ["Host B Gamma"]
            remote_csrf = rem_cat["csrf_token"]
            assert isinstance(remote_csrf, str) and remote_csrf
            assert remote_csrf != gw_cat["csrf_token"]

            st, _, rem_snap = _request(
                gw_port, "GET", f"/hosts/fleet-b/api/v2/repositories/{repo_b.id}/snapshot"
            )
            assert st == 200
            tasks = rem_snap["snapshot"]["payload"]["tasks"]
            assert tasks[0]["title"] == "Remote Fleet Task"
            task_version = rem_snap["workflow"]["versions"]["default:T001"]

            # 3. Preview + Confirm mutation via gateway mutates remote host only
            st, _, preview_payload = _request(
                gw_port,
                "POST",
                f"/hosts/fleet-b/api/v2/repositories/{repo_b.id}/tasks/default/T001/preview",
                headers={"Origin": gw_origin, "X-Anvil-CSRF": remote_csrf},
                body={
                    "action": "claim",
                    "task_version": task_version,
                },
            )
            assert st == 200, preview_payload

            st, _, confirm_payload = _request(
                gw_port,
                "POST",
                f"/hosts/fleet-b/api/v2/repositories/{repo_b.id}/tasks/default/T001/confirm",
                headers={"Origin": gw_origin, "X-Anvil-CSRF": remote_csrf},
                body={"preview_id": preview_payload["preview_id"], "confirmed": True},
            )
            assert st == 200, confirm_payload
            assert confirm_payload["ok"] is True
            assert confirm_payload["action"] == "claim"

            # Gateway's own T001 remains untouched (ready), remote host T001 is claimed
            _, _, gw_snap = _request(
                gw_port, "GET", f"/api/v2/repositories/{repo_a.id}/snapshot"
            )
            assert gw_snap["snapshot"]["payload"]["tasks"][0]["status"] == "ready"
            _, _, rem_snap_after = _request(
                gw_port, "GET", f"/hosts/fleet-b/api/v2/repositories/{repo_b.id}/snapshot"
            )
            assert rem_snap_after["snapshot"]["payload"]["tasks"][0]["status"] == "claimed"

            # 4. Security boundaries: wrong CSRF (e.g. gateway token), untrusted Origin, cross-site, read-only, traversal
            st, _, _ = _request(
                gw_port,
                "POST",
                f"/hosts/fleet-b/api/v2/repositories/{repo_b.id}/tasks/default/T001/preview",
                headers={"Origin": gw_origin, "X-Anvil-CSRF": gw_cat["csrf_token"]},
                body={"action": "release"},
            )
            assert st == 403

            st, _, _ = _request(
                gw_port,
                "POST",
                "/hosts/fleet-b/api/v2/settings/preview",
                headers={"Origin": "https://evil.example.test", "X-Anvil-CSRF": remote_csrf},
                body={},
            )
            assert st == 403

            st, _, _ = _request(
                gw_port,
                "GET",
                "/hosts/fleet-b/api/v2/catalog",
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            assert st == 403

            st, _, _ = _request(
                gateway_ro.server_port,
                "POST",
                "/hosts/fleet-b/api/v2/settings/preview",
                headers={
                    "Origin": f"http://127.0.0.1:{gateway_ro.server_port}",
                    "X-Anvil-CSRF": remote_csrf,
                },
                body={},
            )
            assert st == 405

            for bad_path in (
                "/hosts/unknown-host/api/v2/catalog",
                "/hosts/fleet-b/api/catalog",
                "/hosts/fleet-b/api/v2/../catalog",
                "/hosts/fleet-b/api/v2/%2e%2e/catalog",
                "/hosts/fleet-b/api/v2/./events",
                "/hosts/fleet-b/api/v2/%2e/events",
                "/hosts/fleet-b/api/v2/events#frag",
                "/hosts/fleet-b/api/v2/catalog%01",
                "/hosts/fleet-b/hosts/other/api/v2/catalog",
                "/hosts/fleet-b/api/v2/hosts/other/api/v2/catalog",
            ):
                st, _, _ = _request(gw_port, "GET", bad_path)
                assert st == 404, (bad_path, st)

            # Unsafe query fragments return 400; raw control characters return 400
            st, _, _ = _request(gw_port, "GET", "/hosts/fleet-b/api/v2/catalog?a=1#frag")
            assert st == 400
            with socket.create_connection(("127.0.0.1", gw_port), timeout=5) as raw_sock:
                raw_sock.sendall(
                    f"GET /hosts/fleet-b/api/v2/catalog?a=1\x01 HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{gw_port}\r\nConnection: close\r\n\r\n".encode("latin1")
                )
                raw_status_line = raw_sock.recv(512).split(b"\r\n", 1)[0]
            assert b" 400 " in raw_status_line, raw_status_line

            # Proxied mutation diagnostics preserve /hosts/<id>/api/v2/... target cleanly
            st, _, host_diag = _request(gw_port, "GET", "/api/v2/host")
            assert st == 200
            proxy_logs = [
                entry for entry in host_diag["logs"] if entry["action"] == "api.v2.proxy.mutation"
            ]
            assert proxy_logs
            expected_confirm_target = (
                f"/hosts/fleet-b/api/v2/repositories/{repo_b.id}/tasks/default/T001/confirm"
            )
            assert any(entry["target"] == expected_confirm_target for entry in proxy_logs)

            # 5. Proxied SSE streams hello event and exits promptly when closed
            conn = http.client.HTTPConnection("127.0.0.1", gw_port, timeout=5)
            conn.request("GET", "/hosts/fleet-b/api/v2/events", headers={"Host": f"127.0.0.1:{gw_port}"})
            sse_resp = conn.getresponse()
            assert sse_resp.status == 200
            chunk = sse_resp.read1(4096)
            assert b"event: hello" in chunk
            assert repo_b.id.encode() in chunk
            conn.close()
            # Wait briefly so watch() releases sse_slots cleanly within ~0.2s
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if gateway.sse_slots.acquire(blocking=False):
                    gateway.sse_slots.release()
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("Proxied SSE slot was not released after client disconnect")

    # 6. Stopped remote server maps cleanly to 502 remote_host_unreachable
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]

    loaded_dead = web.load_config(cfg_a)
    loaded_dead.remote_hosts = [
        web.RemoteHost(id="dead-b", label="Offline Host", base_url=f"http://127.0.0.1:{dead_port}")
    ]
    web.save_config(cfg_a, loaded_dead)
    gateway_dead = web.make_server(cfg_a, port=0, allow_writes=False)
    with _running_server(gateway_dead):
        st, _, err_payload = _request(gateway_dead.server_port, "GET", "/hosts/dead-b/api/v2/catalog")
        assert st == 502
        assert err_payload["error"]["code"] == "remote_host_unreachable"


def test_proxy_forwards_filesystem_browse_and_open_close_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("ANVIL_STATE_LAYOUT", raising=False)

    cfg_a, _ = _seed_single_repo_config(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        name="gw-a",
        project_id="gw-a",
        label="Gateway A",
        task_title="Gateway task",
    )
    cfg_b, _ = _seed_single_repo_config(
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        name="ws-b",
        project_id="ws-b",
        label="Remote B",
        task_title="Remote task",
    )
    extra_dir = tmp_path / "extra-remote"
    _init_git_repo(extra_dir)
    extra_sd = _resolve_state_dir(extra_dir)
    extra_sd.mkdir(parents=True, exist_ok=True)
    extra_backend = _new_backend(extra_sd, extra_dir, FrozenClock(datetime(2026, 12, 8, 12, 0, tzinfo=UTC)))
    _seed_project(extra_backend, "extra-remote", "Extra Remote")
    extra_backend.close()

    remote_server = web.make_server(cfg_b, port=0, allow_writes=True, actor="fakoli")
    with _running_server(remote_server):
        remote_port = remote_server.server_port
        loaded_gw = web.load_config(cfg_a)
        loaded_gw.remote_hosts = [
            web.RemoteHost(
                id="fleet-b", label="Remote B", base_url=f"http://127.0.0.1:{remote_port}"
            )
        ]
        web.save_config(cfg_a, loaded_gw)
        gateway = web.make_server(cfg_a, port=0, allow_writes=True, actor="gateway-op")
        with _running_server(gateway):
            gw_port = gateway.server_port
            gw_origin = f"http://127.0.0.1:{gw_port}"
            st_cat, _, remote_cat = _request(gw_port, "GET", "/hosts/fleet-b/api/v2/catalog")
            assert st_cat == 200
            csrf = remote_cat["csrf_token"]

            st_br, _, br_body = _request(
                gw_port,
                "GET",
                f"/hosts/fleet-b/api/v2/filesystem/browse?path={tmp_path}",
            )
            assert st_br == 200
            assert any(e["name"] == "extra-remote" and e["has_anvil_state"] for e in br_body["entries"])

            st_op, _, op_body = _request(
                gw_port,
                "POST",
                "/hosts/fleet-b/api/v2/repositories/open",
                body={"root": str(extra_dir)},
                headers={"Origin": gw_origin, "X-Anvil-CSRF": csrf},
            )
            assert st_op == 200
            opened_id = op_body["repository"]["id"]

            st_cl, _, cl_body = _request(
                gw_port,
                "POST",
                f"/hosts/fleet-b/api/v2/repositories/{opened_id}/close",
                body={},
                headers={"Origin": gw_origin, "X-Anvil-CSRF": csrf},
            )
            assert st_cl == 200
            assert cl_body["repository_id"] == opened_id


def test_proxy_never_forwards_cookies_or_arbitrary_headers(tmp_path: Path) -> None:
    captured_headers: dict[str, str] = {}

    class EchoHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal captured_headers
            captured_headers = {k.lower(): v for k, v in self.headers.items()}
            payload = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            return

    upstream = HTTPServer(("127.0.0.1", 0), EchoHandler)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()
    try:
        cfg_path = tmp_path / "gw-config.json"
        web.save_config(
            cfg_path,
            web.WebConfig(
                remote_hosts=[
                    web.RemoteHost(
                        id="target",
                        label="Target",
                        base_url=f"http://127.0.0.1:{upstream.server_port}",
                    )
                ]
            ),
        )
        gw = web.make_server(cfg_path, port=0, allow_writes=False)
        with _running_server(gw):
            st, _, payload = _request(
                gw.server_port,
                "GET",
                "/hosts/target/api/v2/catalog",
                headers={
                    "Cookie": "authelia_session=TOP_SECRET_COOKIE",
                    "Authorization": "Bearer secret-token",
                    "X-Forwarded-User": "spoofed-user",
                    "Origin": f"http://127.0.0.1:{gw.server_port}",
                },
            )
            assert st == 200
            assert payload == {"ok": True}
            assert "cookie" not in captured_headers
            assert "authorization" not in captured_headers
            assert "x-forwarded-user" not in captured_headers
            assert captured_headers.get("origin") == f"http://127.0.0.1:{upstream.server_port}"
    finally:
        upstream.shutdown()
        upstream.server_close()
        up_thread.join(timeout=5)
