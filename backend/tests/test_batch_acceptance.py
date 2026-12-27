"""Batch submission, real file checks, durable results, and owner-scoped export."""

import asyncio
import importlib
import json
import logging
from datetime import UTC, datetime, timedelta
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage

from deerflow.config.database_config import DatabaseConfig
from deerflow.config.paths import Paths
from deerflow.config.prompt_overlay import PromptOverlay
from deerflow.config.subagent_batches_config import SubagentBatchesConfig
from deerflow.config.subagent_runtime_config import SubagentRuntimeConfig
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config
from deerflow.persistence.subagent_batches import SubagentBatchRepository
from deerflow.sandbox.local.local_sandbox_provider import LocalSandboxProvider
from deerflow.subagents import batch_service
from deerflow.subagents.batch_runtime import BatchSubmitRequest
from deerflow.subagents.config import SubagentConfig
from deerflow.tools.builtins.batch_task_tool import BatchTaskItem, bind_batch_tools


class SubagentStatus(Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    RUNNING = "running"

    @property
    def is_terminal(self):
        return self is not SubagentStatus.RUNNING


@pytest_asyncio.fixture
async def env(monkeypatch, tmp_path):
    paths = Paths(str(tmp_path / "data"))
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    paths.ensure_thread_dirs("thread-1", user_id="user-1")
    provider = LocalSandboxProvider()
    # Import the consumer before patching its source so teardown restores the real provider.
    monkeypatch.setattr("deerflow.sandbox.tools.get_sandbox_provider", lambda: provider)
    monkeypatch.setattr("deerflow.sandbox.sandbox_provider.get_sandbox_provider", lambda: provider)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(batch_service, "resolve_subagent_model_name", lambda *args, **kwargs: "model-a")
    await init_engine_from_config(DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path / "db")))
    repo = SubagentBatchRepository(get_session_factory())
    state = SimpleNamespace(
        paths=paths,
        repo=repo,
        provider=provider,
        calls=[],
        result=SimpleNamespace(status=SubagentStatus.COMPLETED, result="Report claims everything is done", error=None, stop_reason=None, token_usage_records=[], bash_executions=[]),
    )

    class Executor:
        def __init__(self, **kwargs):
            state.calls.append(kwargs)

        def execute_async(self, prompt, task_id=None):
            state.prompt = prompt
            return task_id

    monkeypatch.setattr(batch_service, "SubagentExecutor", Executor)
    monkeypatch.setattr(batch_service, "SubagentStatus", SubagentStatus)
    monkeypatch.setattr(batch_service, "get_background_task_result", lambda _: state.result)
    monkeypatch.setattr(batch_service, "cleanup_background_task", lambda _: None)
    state.service = batch_service.SubagentBatchService(repository=repo, config=SubagentBatchesConfig(), runtime_config=SubagentRuntimeConfig(), app_config=SimpleNamespace())
    try:
        yield state
    finally:
        await state.service.stop()
        await close_engine()


async def _submit(env, criteria=None, *, owner="user-1"):
    item = {"key": "one", "prompt": "Prepare the report"}
    if criteria is not None:
        item["acceptance_criteria"] = criteria
    return await env.service.submit(
        BatchSubmitRequest(
            user_id=owner or "default",
            thread_id="thread-1",
            run_id="run-1",
            tool_call_id="call-1",
            submission_key="run-1:call-1",
            title="Reports",
            subagent_type="general-purpose",
            items=[item],
            max_live_items=1,
            max_running_items=1,
            execution_spec={
                "subagent_config": {"name": "general-purpose", "description": "Worker", "system_prompt": "Work carefully"},
                "user_role": "member",
                **({"anonymous": True} if owner is None else {}),
            },
        )
    )


async def _execute(env):
    await env.service.run_once(now=datetime.now(UTC))
    await asyncio.gather(*list(env.service._executions.values()))


@pytest.mark.asyncio
async def test_account_worker_cannot_resolve_an_anonymous_batch_as_default(env):
    batch = await _submit(env, owner=None)
    env.service._resolve_principal = AsyncMock()
    for _ in range(env.service._config.max_attempts):
        await _execute(env)
    env.service._resolve_principal.assert_not_awaited()
    assert not env.calls
    item = (await env.repo.list_items(batch["id"], user_id="default"))[0]
    assert item["status"] == "failed"


@pytest.mark.asyncio
async def test_tool_preserves_per_item_criteria_and_legacy_shape(env, monkeypatch):
    module = importlib.import_module("deerflow.tools.builtins.batch_task_tool")
    monkeypatch.setattr(module, "get_available_subagent_names", lambda **kwargs: ["general-purpose"])
    monkeypatch.setattr(
        module,
        "get_subagent_config",
        lambda *args, **kwargs: SubagentConfig(name="general-purpose", description="Worker", prompt_overlay=PromptOverlay(prepend="First", append="Last")),
    )
    tools = {tool.name: tool for tool in bind_batch_tools(env.service)}
    dispatch = AIMessage(content="", id="batch-dispatch", tool_calls=[{"name": "batch_task", "id": "c1", "args": {}}])
    runtime = SimpleNamespace(state={"messages": [dispatch]}, context={"thread_id": "thread-1", "user_id": "user-1"}, config={"metadata": {}})
    command = await tools["batch_task"].coroutine(
        runtime=runtime, title="Batch", items=[BatchTaskItem(key="one", prompt="p", acceptance_criteria=["file:../outputs/report.md exists"]), BatchTaskItem(key="two", prompt="q")], subagent_type="general-purpose", tool_call_id="c1"
    )
    result = command.update["messages"][0]
    assert "subagent_batch_id" in result.additional_kwargs, result.content
    batch_id = result.additional_kwargs["subagent_batch_id"]
    items = await env.repo.list_items(batch_id, user_id="user-1")
    assert items[0]["acceptance_criteria"] == ["file:../outputs/report.md exists"]
    assert items[1]["acceptance_criteria"] is None
    await _execute(env)
    assert env.calls[0]["config"].prompt_overlay.apply("core") == "First\n\ncore\n\nLast"


@pytest.mark.asyncio
async def test_completed_batch_records_mixed_checks_and_exports_after_reopen(env, monkeypatch):
    from app.gateway.routers import subagent_batches as router

    output = env.paths.sandbox_outputs_dir("thread-1", user_id="user-1") / "report.md"
    output.write_text("Actual report", encoding="utf-8")
    criteria = ["file_written:../outputs/report.md", "file:../outputs/missing.csv exists", "claims are correct", "tests_passed:pytest tests/check.py"]
    env.result.bash_executions = [{"tool_call_id": "test-run", "tool_name": "bash", "command": "pytest tests/check.py", "output_tail": "3 passed", "status": "success", "shell_persistent": False}]
    batch = await _submit(env, criteria)
    await _execute(env)
    assert env.calls[0]["acceptance_criteria"] == criteria
    # Reopen the repository: query and export cannot rely on an in-memory result.
    repo = SubagentBatchRepository(get_session_factory())
    item = (await repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    assert item["attempt"] == 1
    leaves = item["acceptance_verdict"]["leaves"]
    assert [(leaf["checked"], leaf["holds"]) for leaf in leaves] == [(True, True), (True, False), (False, False), (True, True)]
    assert (await repo.get_batch(batch["id"], user_id="user-1"))["status"] == "completed"
    assert await repo.claim_items(now=datetime.now(UTC) + timedelta(minutes=5), lease_owner="other", lease_seconds=60, limit=1) == []
    assert await repo.list_items(batch["id"], user_id="other") is None
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(subagent_batch_repo=repo)))
    monkeypatch.setattr(router, "get_current_user", AsyncMock(return_value="user-1"))
    listed = await router.list_batch_items.__wrapped__(thread_id="thread-1", batch_id=batch["id"], request=request, offset=0, limit=100, status=None)
    assert listed[0]["acceptance_verdict"] == item["acceptance_verdict"]
    exported = await router.export_batch_results.__wrapped__(thread_id="thread-1", batch_id=batch["id"], request=request)
    rows = [json.loads(line) async for line in exported.body_iterator]
    assert rows[0]["acceptance_verdict"] == item["acceptance_verdict"]
    assert rows[0]["result"] == env.result.result
    assert output.read_text() == "Actual report"


@pytest.mark.asyncio
async def test_json_criterion_survives_batch_execution_and_storage(env):
    """Batches share file admission and acceptance checks, storing execution status separately from syntax verdicts."""
    output = env.paths.sandbox_outputs_dir("thread-1", user_id="user-1") / "report.json"
    output.write_bytes(b'{"incomplete":')
    batch = await _submit(env, ["file:../outputs/report.json json-valid"])
    await _execute(env)
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    leaf = item["acceptance_verdict"]["leaves"][0]
    assert (leaf["family"], leaf["checked"], leaf["holds"]) == ("file_json_valid", True, False)
    assert item["attempt"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "holds"), [(b'{"summary":null,"expectations":[]}', True), (b"{}", False)])
async def test_json_keys_criterion_survives_batch_execution_and_storage(env, content, holds):
    output = env.paths.sandbox_outputs_dir("thread-1", user_id="user-1") / "report.json"
    output.write_bytes(content)
    batch = await _submit(env, ['file:../outputs/report.json json-keys:["summary","expectations"]'])
    await _execute(env)
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    leaf = item["acceptance_verdict"]["leaves"][0]
    assert (leaf["family"], leaf["checked"], leaf["holds"]) == ("file_json_keys", True, holds)


@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "holds"), [(b"# Summary\n## Risks\n", True), (b"# Summary\n", False)])
async def test_markdown_headings_criterion_survives_batch_execution_and_storage(env, content, holds):
    output = env.paths.sandbox_outputs_dir("thread-1", user_id="user-1") / "report.md"
    output.write_bytes(content)
    criterion = 'file:../outputs/report.md markdown-headings:["Summary","Risks"]'
    batch = await _submit(env, [criterion])
    await _execute(env)
    repo = SubagentBatchRepository(get_session_factory())
    item = (await repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    assert item["attempt"] == 1
    assert item["acceptance_criteria"] == [criterion]
    assert item["acceptance_verdict"]["all_hold"] is holds
    leaf = item["acceptance_verdict"]["leaves"][0]
    assert (leaf["family"], leaf["checked"], leaf["holds"]) == ("file_markdown_headings", True, holds)


@pytest.mark.asyncio
async def test_csv_header_criterion_survives_batch_execution_and_storage(env):
    """CSV criteria use the same authorized batch lease and persisted verdict."""
    output = env.paths.sandbox_outputs_dir("thread-1", user_id="user-1") / "report.csv"
    output.write_bytes(b"id,other\n")
    batch = await _submit(env, ['file:../outputs/report.csv csv-columns:["id","name"]'])
    await _execute(env)
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    leaf = item["acceptance_verdict"]["leaves"][0]
    assert (leaf["family"], leaf["checked"], leaf["holds"]) == ("file_csv_columns", True, False)
    assert item["attempt"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("column", [r"\ud800", r"\udfff", r"id\ud800"])
async def test_surrogate_csv_criterion_preserves_completed_execution_after_reopen(env, column):
    output = env.paths.sandbox_outputs_dir("thread-1", user_id="user-1") / "report.csv"
    output.write_bytes(b"id,name\n")
    criterion = f'file:../outputs/report.csv csv-columns:["{column}"]'
    batch = await _submit(env, [criterion])
    await _execute(env)
    repo = SubagentBatchRepository(get_session_factory())
    item = (await repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    assert item["attempt"] == 1
    assert item["acceptance_criteria"] == [criterion]
    assert item["result_preview"] == env.result.result
    leaf = item["acceptance_verdict"]["leaves"][0]
    assert (leaf["checked"], leaf["holds"]) == (False, False)
    json.dumps(item["acceptance_verdict"], ensure_ascii=False).encode("utf-8")
    assert (await repo.get_batch(batch["id"], user_id="user-1"))["status"] == "completed"
    assert await repo.claim_items(now=datetime.now(UTC) + timedelta(minutes=5), lease_owner="other", lease_seconds=60, limit=1) == []


@pytest.mark.asyncio
async def test_no_criteria_skips_checker_and_preserves_success(env, monkeypatch):
    checker = AsyncMock(side_effect=AssertionError("no checklist"))
    monkeypatch.setattr(batch_service, "check_batch_acceptance", checker)
    batch = await _submit(env)
    await _execute(env)
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    assert item["acceptance_verdict"] is None
    checker.assert_not_awaited()


@pytest.mark.asyncio
async def test_criteria_survive_lease_recovery_and_submission_replay(env):
    criteria = ["file:../outputs/report.md exists"]
    first = await _submit(env, criteria)
    replay = await _submit(env, ["different"])
    assert replay["id"] == first["id"]
    now = datetime.now(UTC)
    one = (await env.repo.claim_items(now=now, lease_owner="dead", lease_seconds=1, limit=1))[0]
    two = (await env.repo.claim_items(now=now + timedelta(seconds=2), lease_owner="new", lease_seconds=60, limit=1))[0]
    assert one["id"] == two["id"]
    assert two["acceptance_criteria"] == criteria


@pytest.mark.asyncio
async def test_file_check_cannot_confirm_another_users_file(env):
    env.paths.ensure_thread_dirs("thread-1", user_id="other")
    other_file = env.paths.sandbox_outputs_dir("thread-1", user_id="other") / "secret.txt"
    other_file.write_text("private")
    batch = await _submit(env, [f"file:{other_file} exists"])
    await _execute(env)
    leaf = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]["acceptance_verdict"]["leaves"][0]
    assert leaf["checked"] is False
    assert leaf["holds"] is False


@pytest.mark.asyncio
async def test_checker_error_does_not_retry_successful_execution(env, monkeypatch):
    module = importlib.import_module("deerflow.subagents.batch_acceptance")
    monkeypatch.setattr(module, "check_acceptance_criteria", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("checker failed")))
    batch = await _submit(env, ["claims are correct"])
    await _execute(env)
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    assert item["acceptance_verdict"] is None
    assert item["result_preview"] == env.result.result


@pytest.mark.asyncio
async def test_failed_execution_is_not_checked(env, monkeypatch):
    checker = AsyncMock(side_effect=AssertionError("failed execution must not be checked"))
    monkeypatch.setattr(batch_service, "check_batch_acceptance", checker)
    env.result.status = SubagentStatus.FAILED
    env.result.error = "worker failed"
    batch = await _submit(env, ["file:../outputs/report.md exists"])
    await _execute(env)
    checker.assert_not_awaited()
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "queued"
    assert item["acceptance_verdict"] is None


@pytest.mark.asyncio
async def test_slow_checker_renews_lease_and_stops_after_losing_it(env, monkeypatch):
    started = asyncio.Event()
    drained = asyncio.Event()

    async def check(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            drained.set()

    monkeypatch.setattr(batch_service, "check_batch_acceptance", check)
    env.service._config = env.service._config.model_copy(update={"lease_seconds": 3})
    batch = await _submit(env, ["quality"])
    await env.service.run_once(now=datetime.now(UTC))
    execution = list(env.service._executions.values())[0]
    await asyncio.wait_for(started.wait(), timeout=5)
    # First renewal admitted the checker. Losing the next renewal must drain
    # it and prevent publication, rather than producing a stale verdict.
    renew = AsyncMock(return_value={"valid": False, "cancel_requested": True})
    monkeypatch.setattr(env.repo, "renew_item_lease", renew)
    await asyncio.wait_for(execution, timeout=5)
    renew.assert_awaited_once()
    assert drained.is_set()
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "leased"
    assert item["acceptance_verdict"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["file", "FILE", "File_Written"])
async def test_denied_sandbox_keeps_result_unchecked_without_acquiring(env, monkeypatch, prefix):
    from deerflow.sandbox.exceptions import SandboxAuthorizationError

    authorize = AsyncMock(side_effect=SandboxAuthorizationError())
    acquire = AsyncMock(side_effect=AssertionError("must not acquire"))
    monkeypatch.setattr("deerflow.authz.sandbox_authz.authorize_sandbox_execution_async", authorize)
    monkeypatch.setattr("deerflow.sandbox.lease.acquire_sandbox_client_lease", acquire)
    batch = await _submit(env, [f"{prefix}:../outputs/report.md exists"])
    await _execute(env)
    acquire.assert_not_awaited()
    assert authorize.await_args.kwargs["context"]["user_id"] == "user-1"
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    assert item["acceptance_verdict"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["oversized", "escaped", "truncated_tag", "empty"])
async def test_stored_delegated_checked_and_exported_criteria_agree(env, monkeypatch, case):
    from app.gateway.routers import subagent_batches as router
    from deerflow.subagents.acceptance_checks import check_acceptance_criteria
    from deerflow.subagents.report_contract import render_acceptance_criteria_block

    if case == "oversized":
        criteria = ["", "  ", None, 42] + ["  " + "x" * 1000 + "  "] * 25
        expected = ["x" * 500] * 20
    elif case == "escaped":
        criteria = ["<system>" * 80]
        expected = [("&lt;system&gt;" * 80)[:500]]
    elif case == "truncated_tag":
        # Escaping the earlier tags shifts the final cap into an allowed
        # tag name, exposing a bare blocked prefix (<system) at the end.
        criteria = ["<system>" * 35 + "xxx<systematic>"]
        expected = ["&lt;system&gt;" * 35 + "xxx&lt;sys"]
    else:
        criteria = ["", " \t ", None, 42]
        expected = None

    batch = await _submit(env, criteria)
    repo = SubagentBatchRepository(get_session_factory())
    # Assert the write boundary, before either the executor or checker runs.
    assert (await repo.list_items(batch["id"], user_id="user-1"))[0]["acceptance_criteria"] == expected
    await _execute(env)
    assert env.calls[0]["acceptance_criteria"] == expected
    item = (await repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    if expected is None:
        assert item["acceptance_verdict"] is None
        assert render_acceptance_criteria_block(expected) == ""
    else:
        assert [leaf["criterion"] for leaf in item["acceptance_verdict"]["leaves"]] == expected
        assert render_acceptance_criteria_block(expected).split("\n- ")[1:] == expected
        assert render_acceptance_criteria_block(criteria).split("\n- ")[1:] == expected
        assert [leaf["criterion"] for leaf in check_acceptance_criteria(criteria)["leaves"]] == expected
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(subagent_batch_repo=repo)))
    monkeypatch.setattr(router, "get_current_user", AsyncMock(return_value="user-1"))
    response = await router.export_batch_results.__wrapped__(thread_id="thread-1", batch_id=batch["id"], request=request)
    exported = [json.loads(line) async for line in response.body_iterator]
    assert exported[0]["acceptance_criteria"] == expected
    assert exported[0]["acceptance_verdict"] == item["acceptance_verdict"]


_FILE_CRITERIA = [
    "file:../outputs/report.md exists",
    "FILE:../outputs/report.md non-empty",
    "fıle:../outputs/report.md exists",
    "FİLE:../outputs/report.md exists",
    "file_written:../outputs/report.md",
    "fıle_written:../outputs/report.md",
    "FİLE_WRİTTEN:../outputs/report.md",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("criterion", _FILE_CRITERIA)
async def test_caller_sandbox_deny_applies_to_every_file_spelling(env, monkeypatch, criterion):
    from deerflow.authz import sandbox_authz
    from deerflow.config.authorization_config import AuthorizationConfig, AuthorizationProviderConfig

    env.service._app_config = SimpleNamespace(
        authorization=AuthorizationConfig(
            enabled=True,
            default_role="member",
            provider=AuthorizationProviderConfig(use="deerflow.authz.rbac:RbacAuthorizationProvider", config={"roles": {"member": {"sandbox": {"allow": False}}}}),
        )
    )
    # Embedded callers can have a different policy from the process global.
    monkeypatch.setattr("deerflow.sandbox.tools.safe_app_config", lambda: None)
    authorize = AsyncMock(wraps=sandbox_authz.authorize_sandbox_execution_async)
    acquire = Mock(wraps=env.provider.acquire)
    monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution_async", authorize)
    monkeypatch.setattr(env.provider, "acquire", acquire)
    batch = await _submit(env, [criterion])
    await _execute(env)
    authorize.assert_awaited_once()
    acquire.assert_not_called()
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    assert item["acceptance_verdict"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("criterion", _FILE_CRITERIA)
async def test_allowed_file_spellings_read_under_a_released_holder(env, monkeypatch, criterion):
    from deerflow.sandbox import lease
    from deerflow.subagents.batch_acceptance import check_batch_acceptance

    (env.paths.sandbox_outputs_dir("thread-1", user_id="user-1") / "report.md").write_text("Actual report")
    monkeypatch.setattr("deerflow.sandbox.tools.safe_app_config", lambda: None)
    acquire = AsyncMock(wraps=lease.acquire_sandbox_client_lease)
    release = Mock(wraps=env.provider.release)
    monkeypatch.setattr(lease, "acquire_sandbox_client_lease", acquire)
    monkeypatch.setattr(env.provider, "release", release)
    verdict = await check_batch_acceptance([criterion], batch={"thread_id": "thread-1", "user_id": "user-1", "execution_spec": {}}, app_config=SimpleNamespace(), bash_executions=None)
    acquire.assert_awaited_once()
    release.assert_called_once()
    assert verdict["leaves"][0]["checked"] is True
    assert verdict["leaves"][0]["holds"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("criteria", [["quality"] * 20 + ["file:../outputs/report.md exists"], ["file:missing mode"], ["file:" + "x" * 500 + " exists"]])
async def test_only_effective_file_checks_request_sandbox_access(env, monkeypatch, criteria):
    from deerflow.subagents.batch_acceptance import check_batch_acceptance

    authorize = AsyncMock(side_effect=AssertionError("no effective file check"))
    acquire = Mock(side_effect=AssertionError("no sandbox acquisition"))
    monkeypatch.setattr("deerflow.authz.sandbox_authz.authorize_sandbox_execution_async", authorize)
    monkeypatch.setattr(env.provider, "acquire", acquire)
    verdict = await check_batch_acceptance(criteria, batch={"thread_id": "thread-1", "user_id": "user-1", "execution_spec": {}}, app_config=SimpleNamespace(), bash_executions=None)
    assert all(leaf["family"] == "undecidable" for leaf in verdict["leaves"])
    authorize.assert_not_awaited()
    acquire.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [True, False])
@pytest.mark.parametrize("exists", [True, False])
@pytest.mark.parametrize("owner", ["user-1", "default", None])
async def test_loop_affine_provider_batch_verdicts(env, monkeypatch, tmp_path, allow, exists, owner):
    """A provider constructible only on a running event loop must not turn
    authorized metadata-only verdicts into UNVERIFIED (or leak them on deny):
    the admission decision rides into the worker, which never reconstructs it."""
    import sys
    from types import ModuleType

    from deerflow.authz.provider import AuthzDecision
    from deerflow.config.authorization_config import AuthorizationConfig, AuthorizationProviderConfig

    provider_module = ModuleType("loop_affine_batch_test_provider")
    constructed_on = []
    sandbox_callers = []

    class LoopAffineProvider:
        name = "loop-affine"

        def __init__(self):
            self.loop = asyncio.get_running_loop()
            constructed_on.append(self.loop)

        def authorize(self, request):
            return AuthzDecision(allow=allow)

        async def aauthorize(self, request):
            assert asyncio.get_running_loop() is self.loop
            if request.resource == "sandbox":
                sandbox_callers.append(request.principal.user_id)
            return AuthzDecision(allow=allow)

        def filter_resources(self, principal, resource_type, candidates):
            return list(candidates)

    provider_module.LoopAffineProvider = LoopAffineProvider
    monkeypatch.setitem(sys.modules, provider_module.__name__, provider_module)
    from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.skills_config import SkillsConfig

    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    config = AppConfig(
        models=[ModelConfig(name="gpt-4", model="gpt-4", use="langchain_openai:ChatOpenAI")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        skills=SkillsConfig(path=str(skills_root)),
        authorization=AuthorizationConfig(
            enabled=True,
            fail_closed=True,
            default_role="user",
            provider=AuthorizationProviderConfig(use=f"{provider_module.__name__}:LoopAffineProvider"),
        ),
    )
    set_app_config(config)
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: config)
    env.service._app_config = config
    storage = owner or "default"
    env.paths.ensure_thread_dirs("thread-1", user_id=storage)
    if exists:
        (env.paths.sandbox_outputs_dir("thread-1", user_id=storage) / "report.md").write_text("Actual report", encoding="utf-8")

    batch = await _submit(env, ["file:../outputs/report.md exists"], owner=owner)
    await _execute(env)
    item = (await env.repo.list_items(batch["id"], user_id=storage))[0]
    assert item["status"] == "succeeded"
    # The admission decision is constructed on the owning loop. (The local
    # provider's skills projection may also touch the provider; that existing
    # path swallows its own failures and is not the acceptance gate.)
    assert asyncio.get_running_loop() in constructed_on
    assert sandbox_callers == [owner]
    if allow:
        leaf = item["acceptance_verdict"]["leaves"][0]
        assert (leaf["checked"], leaf["holds"]) == (True, exists)
        if not exists:
            assert leaf["detail"] == "file does not exist"
    else:
        assert item["acceptance_verdict"] is None
    reset_app_config()


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_live", [False, True])
async def test_batch_acceptance_revalidates_live_principal_and_discards_stale_claims(env, monkeypatch, tmp_path, caplog, allow_live):
    import sys
    from types import ModuleType

    from deerflow.authz.provider import AuthzDecision, Principal
    from deerflow.config.app_config import AppConfig, reset_app_config, set_app_config
    from deerflow.config.authorization_config import AuthorizationConfig, AuthorizationProviderConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.skills_config import SkillsConfig

    observed = []
    provider_module = ModuleType("batch_acceptance_live_principal_provider")

    class LivePrincipalProvider:
        name = "live-principal"

        def authorize(self, request):
            observed.append(request.principal)
            allowed = bool(request.principal.attributes.get("live_grant")) and not request.principal.attributes.get("stale_grant")
            return AuthzDecision(allow=allowed)

        async def aauthorize(self, request):
            return self.authorize(request)

        def filter_resources(self, principal, resource_type, candidates):
            return list(candidates)

    provider_module.LivePrincipalProvider = LivePrincipalProvider
    monkeypatch.setitem(sys.modules, provider_module.__name__, provider_module)

    skills_root = tmp_path / "skills-live"
    skills_root.mkdir()
    config = AppConfig(
        models=[ModelConfig(name="gpt-4", model="gpt-4", use="langchain_openai:ChatOpenAI")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider"),
        skills=SkillsConfig(path=str(skills_root)),
        authorization=AuthorizationConfig(
            enabled=True,
            fail_closed=True,
            default_role="member",
            provider=AuthorizationProviderConfig(use=f"{provider_module.__name__}:LivePrincipalProvider"),
        ),
    )
    set_app_config(config)
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.sandbox.tools.safe_app_config", lambda: None)

    try:
        (env.paths.sandbox_outputs_dir("thread-1", user_id="user-1") / "report.md").write_text("Actual report", encoding="utf-8")
        acquire = Mock(wraps=env.provider.acquire)
        monkeypatch.setattr(env.provider, "acquire", acquire)

        async def resolve(_batch):
            return Principal(
                user_id="user-1",
                role="member",
                oauth_provider="live-oauth",
                oauth_id="live-id",
                attributes={"live_grant": True} if allow_live else {},
            )

        env.service._app_config = config
        env.service._resolve_principal = resolve
        batch = await env.service.submit(
            BatchSubmitRequest(
                user_id="user-1",
                thread_id="thread-1",
                run_id="run-1",
                tool_call_id="call-1",
                submission_key="run-1:call-1",
                title="Reports",
                subagent_type="general-purpose",
                items=[{"key": "one", "prompt": "Prepare the report", "acceptance_criteria": ["file:../outputs/report.md exists"]}],
                max_live_items=1,
                max_running_items=1,
                execution_spec={
                    "subagent_config": {"name": "general-purpose", "description": "Worker", "system_prompt": "Work carefully"},
                    "user_role": "member",
                    "oauth_provider": "stale-oauth",
                    "oauth_id": "stale-id",
                    "authz_attributes": {"stale_grant": True, "live_grant": True},
                },
            )
        )
        with caplog.at_level(logging.WARNING, logger="deerflow.subagents.batch_service"):
            await _execute(env)

        assert len(observed) == 1
        assert observed[0].oauth_provider == "live-oauth"
        assert observed[0].oauth_id == "live-id"
        assert "stale_grant" not in observed[0].attributes
        item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
        assert item["status"] == "succeeded"
        warnings = [record.getMessage() for record in caplog.records if record.name == "deerflow.subagents.batch_service"]
        if allow_live:
            acquire.assert_called_once()
            leaf = item["acceptance_verdict"]["leaves"][0]
            assert (leaf["checked"], leaf["holds"]) == (True, True)
            assert not any("Batch acceptance check denied by authorization" in msg for msg in warnings)
        else:
            acquire.assert_not_called()
            assert item["acceptance_verdict"] is None
            assert any("Batch acceptance check denied by authorization" in msg and "SandboxAuthorizationError" in msg for msg in warnings)
            assert not any("Batch acceptance check failed" in msg for msg in warnings)
    finally:
        reset_app_config()


@pytest.mark.asyncio
async def test_mid_run_owner_revocation_blocks_acceptance_sandbox_lease(env, monkeypatch, caplog):
    from deerflow.authz import sandbox_authz
    from deerflow.authz.provider import Principal

    calls = 0

    async def resolve(_batch):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Principal(user_id="user-1", role="member")
        raise PermissionError("Batch owner is no longer active")

    authorize = AsyncMock(wraps=sandbox_authz.authorize_sandbox_execution_async)
    acquire = Mock(wraps=env.provider.acquire)
    monkeypatch.setattr(sandbox_authz, "authorize_sandbox_execution_async", authorize)
    monkeypatch.setattr(env.provider, "acquire", acquire)
    env.service._resolve_principal = resolve

    batch = await _submit(env, ["file:../outputs/report.md exists"])
    with caplog.at_level(logging.WARNING, logger="deerflow.subagents.batch_service"):
        await _execute(env)

    assert calls == 2
    authorize.assert_not_awaited()
    acquire.assert_not_called()
    item = (await env.repo.list_items(batch["id"], user_id="user-1"))[0]
    assert item["status"] == "succeeded"
    assert item["acceptance_verdict"] is None
    warnings = [record.getMessage() for record in caplog.records if record.name == "deerflow.subagents.batch_service"]
    assert any("Batch acceptance check denied by authorization" in msg and "PermissionError" in msg for msg in warnings)
    assert not any("Batch acceptance check failed" in msg for msg in warnings)


@pytest.mark.asyncio
async def test_check_batch_acceptance_rejects_mismatched_principal_owner(env, monkeypatch):
    from deerflow.authz.provider import Principal
    from deerflow.subagents.batch_acceptance import check_batch_acceptance

    authorize = AsyncMock(side_effect=AssertionError("must not authorize mismatched owner"))
    acquire = Mock(side_effect=AssertionError("must not acquire sandbox"))
    monkeypatch.setattr("deerflow.authz.sandbox_authz.authorize_sandbox_execution_async", authorize)
    monkeypatch.setattr(env.provider, "acquire", acquire)

    async def resolve():
        return Principal(user_id="other-user", role="admin")

    with pytest.raises(PermissionError, match="does not match its owner"):
        await check_batch_acceptance(
            ["file:../outputs/report.md exists"],
            batch={"thread_id": "thread-1", "user_id": "user-1", "execution_spec": {"user_role": "member"}},
            app_config=SimpleNamespace(),
            bash_executions=None,
            principal_resolver=resolve,
        )
    authorize.assert_not_awaited()
    acquire.assert_not_called()


@pytest.mark.asyncio
async def test_evidence_only_criteria_skip_principal_revalidation(env, monkeypatch):
    from deerflow.subagents.batch_acceptance import check_batch_acceptance

    resolver = AsyncMock(side_effect=AssertionError("evidence-only criteria must not revalidate principal"))
    authorize = AsyncMock(side_effect=AssertionError("no effective file check"))
    monkeypatch.setattr("deerflow.authz.sandbox_authz.authorize_sandbox_execution_async", authorize)

    verdict = await check_batch_acceptance(
        ["quality"],
        batch={"thread_id": "thread-1", "user_id": "user-1", "execution_spec": {}},
        app_config=SimpleNamespace(),
        bash_executions=None,
        principal_resolver=resolver,
    )
    assert verdict is not None
    resolver.assert_not_awaited()
    authorize.assert_not_awaited()


@pytest.mark.asyncio
async def test_file_acceptance_without_principal_resolver_logs_warning(env, caplog):
    from deerflow.subagents.batch_acceptance import check_batch_acceptance

    (env.paths.sandbox_outputs_dir("thread-1", user_id="user-1") / "report.md").write_text("Actual report", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="deerflow.subagents.batch_acceptance"):
        verdict = await check_batch_acceptance(
            ["file:../outputs/report.md exists"],
            batch={"thread_id": "thread-1", "user_id": "user-1", "execution_spec": {}},
            app_config=SimpleNamespace(),
            bash_executions=None,
            principal_resolver=None,
        )
    assert verdict is not None
    assert any("without a principal resolver" in record.getMessage() for record in caplog.records if record.name == "deerflow.subagents.batch_acceptance")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="deerflow.subagents.batch_acceptance"):
        evidence_verdict = await check_batch_acceptance(
            ["quality"],
            batch={"thread_id": "thread-1", "user_id": "user-1", "execution_spec": {}},
            app_config=SimpleNamespace(),
            bash_executions=None,
            principal_resolver=None,
        )
    assert evidence_verdict is not None
    assert not [record for record in caplog.records if record.name == "deerflow.subagents.batch_acceptance"]
