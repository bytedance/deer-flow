"""Authorization regression tests for the skills router.

Custom skill SKILL.md content is injected into every user's agent system
prompt. The mutating endpoints that write global shared state (install,
toggle PUBLIC skills, edit/delete custom skill content, and the endpoints
that expose raw custom-skill content/history) must be admin-only, matching
the MCP router which guards the equivalent global extensions_config mutations
with ``require_admin_user``.

Under per-user skill isolation, ``list_custom_skills`` is open to all
authenticated users (they see only their own custom skills), but all other
custom-skill endpoints remain admin-only because they write global state
(install writes to the shared archive, toggle writes extensions_config.json
for PUBLIC skills, and edit/delete modify the on-disk skill tree).

These tests pin the access-control boundary: a normal authenticated
(non-admin) user must receive 403 on every guarded endpoint.
"""

from __future__ import annotations

import errno
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from _router_auth_helpers import make_authed_test_app
from fastapi import FastAPI
from fastapi.testclient import TestClient
from support.symlinks import symlink_or_skip

from app.gateway.auth.models import User
from app.gateway.deps import get_config
from app.gateway.routers import skills as skills_router
from deerflow.config.authorization_config import AuthorizationConfig


def _make_user(system_role: str) -> User:
    return User(email=f"{system_role}-test@example.com", password_hash="x", system_role=system_role, id=uuid4())


def _make_app(*, system_role: str) -> FastAPI:
    config = SimpleNamespace(
        skills=SimpleNamespace(get_skills_path=lambda: "/tmp/skills", container_path="/mnt/skills", use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage"),
        skill_evolution=SimpleNamespace(enabled=True, moderation_model_name=None),
    )
    app = make_authed_test_app(user_factory=lambda: _make_user(system_role))
    app.state.config = config
    app.dependency_overrides[get_config] = lambda: config
    app.include_router(skills_router.router)
    return app


# (method, path, json_body) for every endpoint that must require admin.
# Under per-user skill isolation, list_custom_skills is open to normal users
# (they see only their own skills), so it is NOT in this list.
# All other mutating endpoints write/read global shared state and must be
# admin-only. PUT /api/skills/{name} is included: toggling enabled writes
# the shared extensions_config.json (for PUBLIC skills) and changes every
# tenant's injected skill set.
_GUARDED_ENDPOINTS = [
    ("post", "/api/skills/install", {"thread_id": "t1", "path": "mnt/user-data/outputs/x.skill"}),
    ("post", "/api/skills/reload", None),
    ("get", "/api/skills/custom/demo", None),
    ("put", "/api/skills/custom/demo", {"content": "---\nname: demo\ndescription: hijacked\n---\n"}),
    ("delete", "/api/skills/custom/demo", None),
    ("get", "/api/skills/custom/demo/history", None),
    ("post", "/api/skills/custom/demo/rollback", {"history_index": -1}),
    ("put", "/api/skills/demo", {"enabled": False}),
]


def test_non_admin_is_forbidden_on_all_mutating_skills_endpoints():
    """A normal (non-admin) authenticated user must get 403, never 200/500.

    403 proves the admin guard fired before any business logic ran. If the
    guard were missing the request would instead reach the handler and return
    200 or a 4xx/5xx from the storage layer.
    """
    app = _make_app(system_role="user")
    with TestClient(app) as client:
        for method, path, body in _GUARDED_ENDPOINTS:
            resp = getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)
            assert resp.status_code == 403, f"{method.upper()} {path} expected 403 for non-admin, got {resp.status_code}"


def test_non_admin_upload_is_rejected_before_multipart_parsing(monkeypatch):
    parse_called = False

    async def _unexpected_parse(request):
        nonlocal parse_called
        parse_called = True
        raise AssertionError("multipart parsing ran before the admin guard")

    monkeypatch.setattr(skills_router, "_parse_skill_archive_form", _unexpected_parse)
    app = _make_app(system_role="user")

    with TestClient(app) as client:
        response = client.post(
            "/api/skills/install/upload",
            files={"archive": ("demo.skill", b"archive bytes", "application/octet-stream")},
        )

    assert response.status_code == 403
    assert parse_called is False


def test_basic_skill_listing_stays_open_to_normal_users(monkeypatch):
    """The basic list/detail endpoints expose only name/description and are
    needed by the normal-user UI, so they must NOT be admin-gated.

    Under per-user skill isolation, ``list_custom_skills`` (GET /api/skills/custom)
    is also open to normal users — they see only their own custom skills.
    """

    def _load_skills(*, enabled_only: bool):
        from pathlib import Path

        from deerflow.skills.types import Skill

        return [
            Skill(
                name="demo",
                description="d",
                license="MIT",
                skill_dir=Path("/tmp/demo"),
                skill_file=Path("/tmp/demo/SKILL.md"),
                relative_path=Path("demo"),
                category="public",
                enabled=True,
            )
        ]

    app = _make_app(system_role="user")
    # list_skills reads config.authorization.fail_closed even when
    # authorization is disabled (mirroring list_models); give the fake the
    # real disabled shape so the open-to-normal-users path stays exercised.
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(authorization=AuthorizationConfig(enabled=False))
    monkeypatch.setattr(skills_router, "_get_user_skill_storage", lambda cfg: SimpleNamespace(load_skills=_load_skills))
    with TestClient(app) as client:
        assert client.get("/api/skills").status_code == 200
        assert client.get("/api/skills/custom").status_code == 200
        assert client.get("/api/skills/demo").status_code == 200


def test_enable_toggle_allowed_for_admin(monkeypatch, tmp_path):
    """`PUT /api/skills/{name}` writes the shared extensions_config.json, so it
    is admin-only. This confirms the guard does not block a legitimate admin.
    """
    from pathlib import Path

    from deerflow.skills.types import Skill

    config_path = tmp_path / "extensions_config.json"
    config_path.write_text(
        json.dumps(
            {
                "mcpServers": {},
                "skills": {},
                "middlewares": ["pkg:Middleware"],
                "mcpInterceptors": ["pkg.interceptor:build"],
            }
        ),
        encoding="utf-8",
    )

    def _load_skills(*, enabled_only: bool):
        saved = json.loads(config_path.read_text(encoding="utf-8"))["skills"]
        return [
            Skill(
                name="demo",
                description="d",
                license="MIT",
                skill_dir=Path("/tmp/demo"),
                skill_file=Path("/tmp/demo/SKILL.md"),
                relative_path=Path("demo"),
                category="public",
                enabled=saved.get("demo", {}).get("enabled", True),
            )
        ]

    app = _make_app(system_role="admin")
    # Not a real LocalSkillStorage instance, so _write_extensions_skill_state's
    # projection-mutation branch is skipped (nullcontext) and it reads the
    # config_path fresh via ExtensionsConfig.from_file.
    monkeypatch.setattr(skills_router, "_get_user_skill_storage", lambda cfg: SimpleNamespace(load_skills=_load_skills))
    monkeypatch.setattr(skills_router, "reload_extensions_config", lambda: None)
    monkeypatch.setattr(skills_router.ExtensionsConfig, "resolve_config_path", staticmethod(lambda _config_path=None: config_path))

    with TestClient(app) as client:
        resp = client.put("/api/skills/demo", json={"enabled": False})
        assert resp.status_code == 200, f"admin toggle should succeed, got {resp.status_code}"
        assert resp.json()["enabled"] is False
    written = json.loads(config_path.read_text(encoding="utf-8"))
    assert written["middlewares"] == ["pkg:Middleware"]
    assert written["mcpInterceptors"] == ["pkg.interceptor:build"]


@pytest.mark.parametrize("switch_at", ["validation", "reload", "in-place-sync", "local-invalidation", "same-path-reload", "malformed-replacement", "schema-invalid-replacement"])
def test_skill_toggle_reports_rotation_and_invalidates_committed_destination(monkeypatch, tmp_path, switch_at):
    from deerflow.agents.lead_agent import prompt
    from deerflow.config.app_config import AppConfig
    from deerflow.config.shared_reset_marker import SharedResetChange, SharedResetMarkerTracker

    skill = tmp_path / "skills" / "public" / "demo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: demo\ndescription: Demo\n---\n", encoding="utf-8")
    app_config = AppConfig.model_validate({"sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "skills": {"path": str(tmp_path / "skills")}})
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    configured, replacement, retired, live = (tmp_path / name for name in ("config.json", "replacement", "retired.json", "live.json"))
    original = {"skills": {"demo": {"enabled": True}}}
    for path in (retired, live):
        path.write_text(json.dumps(original), encoding="utf-8")
    invalid_content = {"malformed-replacement": "{", "schema-invalid-replacement": '{"skills": []}'}.get(switch_at)
    if invalid_content is not None:
        live.write_text(invalid_content, encoding="utf-8")
    symlink_or_skip(configured, retired)
    symlink_or_skip(replacement, live)
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(configured))

    marker = prompt.SKILLS_CACHE_RESET_MARKER
    retired_peer = SharedResetMarkerTracker(marker, resolve_config_path=lambda: retired, poll_interval_seconds=0)
    assert retired_peer.poll() is None
    validate = skills_router.validate_raw_extensions_config
    reload = skills_router.reload_extensions_config

    def validate_then_switch(document):
        parsed = validate(document)
        replacement.replace(configured)
        return parsed

    def reload_then_switch():
        parsed = reload()
        if switch_at == "same-path-reload":
            peer = retired.with_suffix(".peer")
            peer.write_text(json.dumps(original), encoding="utf-8")
            peer.replace(retired)
        else:
            replacement.replace(configured)
        return parsed

    def clear_then_switch():
        clear()
        replacement.replace(configured)

    def require_in_place_write(source, destination):
        if destination == retired:
            raise OSError(errno.EBUSY, "fixture destination disallows rename")
        return real_replace(source, destination)

    def fail_live_fsync(fd):
        if os.path.samestat(os.fstat(fd), retired.stat()):
            replacement.replace(configured)
            raise OSError(errno.EIO, "fixture destination sync failure")
        return real_fsync(fd)

    real_replace = os.replace
    real_fsync = os.fsync
    clear = skills_router.clear_skills_system_prompt_cache
    app = _make_app(system_role="admin")
    app.dependency_overrides[get_config] = lambda: app_config
    if switch_at == "validation":
        monkeypatch.setattr(skills_router, "validate_raw_extensions_config", validate_then_switch)
    elif switch_at in {"reload", "same-path-reload"}:
        monkeypatch.setattr(skills_router, "reload_extensions_config", reload_then_switch)
    elif switch_at == "local-invalidation" or invalid_content is not None:
        monkeypatch.setattr(skills_router, "clear_skills_system_prompt_cache", clear_then_switch)
    else:
        monkeypatch.setattr(os, "replace", require_in_place_write)
        monkeypatch.setattr(os, "fsync", fail_live_fsync)
    with TestClient(app) as client:
        response = client.put("/api/skills/demo", json={"enabled": False})
    assert response.status_code == (500 if switch_at == "in-place-sync" else 409), response.text
    if switch_at == "in-place-sync":
        assert response.json() == {"detail": "Failed to update skill."}
    if invalid_content is not None:
        assert live.read_text(encoding="utf-8") == invalid_content
    else:
        assert json.loads(live.read_text(encoding="utf-8")) == original
    assert marker.read(live) == (None, None)
    change = retired_peer.poll()
    if switch_at == "validation":
        assert json.loads(retired.read_text(encoding="utf-8")) == original
        assert change is None
    else:
        assert json.loads(retired.read_text(encoding="utf-8"))["skills"]["demo"]["enabled"] is (switch_at == "same-path-reload")
        payload, _ = marker.read(retired)
        assert payload is not None
        assert change == SharedResetChange(None, payload.generation)


@pytest.mark.parametrize("entry", ["gateway", "embedded"])
@pytest.mark.parametrize("failure", ["marker-replace", "config-fsync"])
def test_failed_skill_update_rebuilds_the_committed_public_projection(tmp_path, monkeypatch, entry, failure):
    from deerflow.agents.lead_agent.prompt import SKILLS_CACHE_RESET_MARKER
    from deerflow.client import DeerFlowClient
    from deerflow.config.app_config import AppConfig
    from deerflow.skills.projection import ensure_skill_projections

    skills_root = tmp_path / "skills"
    for name in ("demo", "unrelated"):
        skill = skills_root / "public" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\ndescription: Demo\n---\n", encoding="utf-8", newline="\n")
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        f"sandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\nskills:\n  path: {json.dumps(str(skills_root))}\n",
        encoding="utf-8",
        newline="\n",
    )
    config_path = tmp_path / "extensions.json"
    config_path.write_text('{"skills": {}}', encoding="utf-8")
    monkeypatch.setenv("DEER_FLOW_CONFIG_PATH", str(yaml_path))
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("deerflow.config.paths._paths", None)
    app_config = AppConfig.from_file(yaml_path)
    storage = skills_router._get_user_skill_storage(app_config)
    view = ensure_skill_projections(storage).public
    demo = view / "demo" / "SKILL.md"
    unrelated = view / "unrelated" / "SKILL.md"
    assert demo.is_file() and unrelated.is_file()
    target = config_path.resolve()
    marker_path = SKILLS_CACHE_RESET_MARKER.path_for(target)
    original_target = target.stat()
    real_replace = os.replace
    real_fsync = os.fsync
    injected = []

    def replace(source, destination):
        if failure == "config-fsync" and destination == target:
            raise OSError(errno.EBUSY, "fixture requires an in-place write")
        if failure == "marker-replace" and destination == marker_path:
            injected.append(failure)
            raise OSError(errno.ENOSPC, "fixture cannot write the reset marker")
        real_replace(source, destination)

    def fsync(fd):
        if failure == "config-fsync" and os.path.samestat(os.fstat(fd), original_target):
            injected.append(failure)
            raise OSError(errno.EIO, "fixture cannot sync the live configuration")
        real_fsync(fd)

    with monkeypatch.context() as io_fault:
        io_fault.setattr(os, "replace", replace)
        io_fault.setattr(os, "fsync", fsync)
        if entry == "gateway":
            app = _make_app(system_role="admin")
            app.dependency_overrides[get_config] = lambda: app_config
            with TestClient(app) as client:
                reply = client.put("/api/skills/demo", json={"enabled": False})
            assert reply.status_code == 500
            assert reply.json() == {"detail": "Failed to update skill."}
        else:
            client = DeerFlowClient(config_path=str(yaml_path))
            with pytest.raises(OSError) as error:
                client.update_skill("demo", enabled=False)
            assert error.value.errno == (errno.ENOSPC if failure == "marker-replace" else errno.EIO)
    assert injected == [failure]
    assert json.loads(config_path.read_text(encoding="utf-8"))["skills"]["demo"]["enabled"] is False
    assert not demo.exists()
    assert unrelated.is_file()
