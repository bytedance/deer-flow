"""Offline tests of the search-query benchmark using synthetic backstories."""

import csv
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from deerflow_extension_api import AgentAssemblyDescriptor
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from deerflow.runtime.assembly_evidence import project_assembly_evidence
from deerflow.runtime.serialization import serialize_channel_values_for_api
from scripts.benchmark.search_query import gateway, prepare, run
from scripts.benchmark.search_query.metrics import lexical

pytestmark = pytest.mark.benchmark


def test_parse_quoted_backstories_and_separate_references():
    data = b'UQV100Id,Backstory,Top 5 SpelledNormQueries\r\ns1,"First line,\nsecond line", moon rock |lunar rock|  \r\n'
    assert run.parse_cases(data) == [run.Case("s1", "First line,\nsecond line", ["moon rock", "lunar rock"])]


@pytest.mark.parametrize(
    "body",
    [
        b"UQV100Id,Backstory,Top 5 SpelledNormQueries\n",
        b"UQV100Id,Backstory,Top 5 SpelledNormQueries\ns1, ,q\n",
        b"UQV100Id,Backstory,Top 5 SpelledNormQueries\ns1,story,\n",
        b"UQV100Id,Backstory,Top 5 SpelledNormQueries\ns1,a,q\ns1,b,q\n",
        b"UQV100Id,Backstory\ns1,a\n",
    ],
)
def test_parse_cases_rejects_blank_duplicate_or_malformed_rows(body):
    with pytest.raises(ValueError):
        run.parse_cases(body)


def test_latest_dataset_orders_folders_by_date_not_text(tmp_path):
    for name in ["31-12-25", "02-01-26", "15-11-25", "not-a-date"]:
        (tmp_path / name / "dataset").mkdir(parents=True)
        (tmp_path / name / "dataset" / run.DATASET_NAME).write_text("x")
    assert run.latest_dataset(tmp_path) == tmp_path / "02-01-26" / "dataset" / run.DATASET_NAME


def test_latest_dataset_requires_prepare(tmp_path):
    with pytest.raises(FileNotFoundError, match="Run prepare.py first"):
        run.latest_dataset(tmp_path / "missing")
    (tmp_path / "01-01-26").mkdir()
    with pytest.raises(FileNotFoundError, match="Run prepare.py first"):
        run.latest_dataset(tmp_path)


def test_cli_unreachable_gateway_names_url(tmp_path, monkeypatch):
    dataset = tmp_path / "d.csv"
    dataset.write_bytes(b"UQV100Id,Backstory,Top 5 SpelledNormQueries\ns1,Need,query\n")
    artifact = tmp_path / "a.yaml"
    artifact.write_bytes(b"x\n")
    monkeypatch.setattr(sys, "argv", ["benchmark", "--dataset", str(dataset), "--gateway-revision", "r", "--output-dir", str(tmp_path / "out")])
    monkeypatch.setenv("DEERFLOW_BENCHMARK_URL", "http://benchmark.test/api")
    monkeypatch.setattr(run.semantic, "load_encoder", lambda: pytest.fail("Gateway check must precede the encoder"))

    def refuse(request):
        raise httpx.ConnectError("refused")

    client_type = httpx.Client
    monkeypatch.setattr(run.httpx, "Client", lambda **kwargs: client_type(**kwargs, transport=httpx.MockTransport(refuse)))
    with pytest.raises(ConnectionError, match=r"http://benchmark.test/api.*Start it first"):
        run.main()


def test_cli_remote_gateway_requires_explicit_revision(monkeypatch, capsys):
    # The runner checkout's SHA must never stand in for a remote deployment's revision.
    monkeypatch.setattr(sys, "argv", ["benchmark", "--url", "http://benchmark.test/api"])
    monkeypatch.setattr(run, "git", lambda *args, **kwargs: pytest.fail("A remote run must not fall back to the local checkout"))
    with pytest.raises(SystemExit):
        run.main()
    assert "--gateway-revision is required with --url" in capsys.readouterr().err


def test_cli_without_prepared_dataset_says_run_prepare(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "RUNS_DIR", tmp_path)
    config = tmp_path / "config.yaml"
    config.write_bytes(b"x\n")
    extensions = tmp_path / "extensions.json"
    extensions.write_bytes(b"{}\n")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions))
    monkeypatch.setattr(run, "DEFAULT_CONFIG", config)
    monkeypatch.delenv("DEERFLOW_BENCHMARK_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["benchmark", "--gateway-revision", "r"])
    with pytest.raises(FileNotFoundError, match="Run prepare.py first"):
        run.main()


def test_lexical_metric():
    assert lexical.similarity("Rock, ROCK! 🌙", "moon rock") == 0.5
    assert lexical.similarity("lunar", "moon") == 0
    assert lexical.similarity("cost of tea", "TEA OF COST") == 1


class FixtureModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def assembly(thread_id, run_id):
    descriptor = AgentAssemblyDescriptor(
        namespace="deerflow",
        agent_name="synthetic",
        requested_model=None,
        effective_model="fixture-model",
        model_parameters={"temperature": 0, "seed": 42, "api_key": "private-provider-key"},
        thinking_enabled=False,
        reasoning_effort=None,
        base_prompt_hash="synthetic-prompt",
        tools=(),
        middlewares=(),
        deferred_tool_names=(),
        enabled_skills=(),
        effective_policies={},
    )
    return project_assembly_evidence(descriptor, thread_id=thread_id, run_id=run_id)


def test_first_search_and_per_backstory_report(tmp_path):
    executed = []

    @tool
    def web_search(query: str) -> str:
        """Synthetic search tool."""
        pytest.fail("The captured search batch must never execute")

    @tool
    def lookup(query: str) -> str:
        """Synthetic preparatory tool."""
        executed.append(query)
        return "Prepared"

    def call(name, query, identifier):
        return {"id": identifier, "name": name, "args": {"query": query}}

    search = AIMessage(content="", tool_calls=[call("web_search", "moon rock", "search")])
    preparation = AIMessage(content="", tool_calls=[call("lookup", "prepare", "lookup")])
    responses = [
        [AIMessage(content="", tool_calls=[call("lookup", "not executed", "a"), call("web_search", "moon rock", "b"), call("web_search", "ignored", "c")])],
        [preparation, search],
        [AIMessage(content="An answer.")],
        [AIMessage(content="", tool_calls=[call("lookup", "prepare", f"loop-{i}")]) for i in range(3)],
        [AIMessage(content="", tool_calls=[call("web_search", " ", "e"), call("web_search", "later", "f")])],
        [search],  # Gateway error before checkpoint.
        [preparation, AIMessage(content="An answer after preparation.")],
    ]
    cases = [run.Case(f"s{i}", f"Synthetic story {i}", ["moon rock", "stone"]) for i in range(len(responses))]
    threads = []
    graphs = {}
    records = {}
    invocations = {}

    def transport(request):
        if request.method == "GET":
            return httpx.Response(200, json=list(reversed(records[threads[-1]])))
        body = json.loads(request.content)
        if request.url.path == "/api/threads":
            assert body == {}
            threads.append(str(len(threads)))
            model = FixtureModel(responses=[message.model_copy(deep=True) for message in responses[len(threads) - 1]])
            graphs[threads[-1]] = create_agent(model, tools=[lookup, web_search], checkpointer=InMemorySaver(), interrupt_before=["tools"])
            records[threads[-1]] = []
            invocations[threads[-1]] = 0
            return httpx.Response(200, json={"thread_id": threads[-1]})
        assert request.url.path == f"/api/threads/{threads[-1]}/runs/wait"
        case = cases[len(threads) - 1]
        count = invocations[threads[-1]]
        assert body["input"] == ({"messages": [{"role": "user", "content": case.backstory}]} if count == 0 else None)
        assert body["context"] == {"model_name": "fixture-model", "subagent_enabled": False}
        assert body["interrupt_before"] == ["tools"]
        assert "interrupt_after" not in body
        invocations[threads[-1]] += 1
        if case == cases[5]:
            return httpx.Response(200, json={"status": "error", "__error__": {"message": "sensitive detail"}})
        state = graphs[threads[-1]].invoke(body["input"], {"configurable": {"thread_id": threads[-1]}})
        identifier = f"run-{threads[-1]}-{count}"
        proof = assembly(threads[-1], identifier)
        records[threads[-1]].append({"run_id": identifier, "metadata": {"deerflow_assembly_evidence": proof}, "kwargs": {"api_key": "private-provider-key"}})
        return httpx.Response(200, json=serialize_channel_values_for_api(state))

    class Encoder:
        def encode(self, strings, *, normalize_embeddings, show_progress_bar):
            assert normalize_embeddings
            assert strings == ["moon rock", "moon rock", "stone"]
            return np.array([[1, 0], [1, 0], [0, 1]])

    output = tmp_path / "run"
    with httpx.Client(base_url="http://benchmark.test/api/", transport=httpx.MockTransport(transport)) as client:
        summary = run.run(cases, client, "fixture-model", Encoder(), output, {"synthetic": True}, max_decisions=3)
    assert executed == ["prepare"] * 4
    assert len(threads) == len(cases)
    assert list(invocations.values()) == [1, 2, 1, 3, 1, 1, 2]
    with (output / "results.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    first = rows[0]
    assert first["backstory"] == cases[0].backstory
    assert json.loads(first["human_queries"]) == cases[0].references
    assert (first["case_id"], first["generated_query"], first["reference_count"]) == ("s0", "moon rock", "2")
    assert float(first["semantic_mean"]) == float(first["lexical_jaccard_mean"]) == 0.5
    assert "style_mean" not in first
    assert first["model"] == "fixture-model"
    assert [row["outcome"] for row in rows] == ["scored", "scored", "direct_answer", "decision_limit", "error", "error", "direct_answer"]
    assert all(row["semantic_mean"] == row["lexical_jaccard_mean"] == "" for row in rows[2:])
    assert set(summary) == {"backstories", "outcomes", "coverage", "scored_means", "provenance"}
    assert summary["scored_means"] == {"semantic_mean": 0.5, "lexical_jaccard_mean": 0.5}
    assert summary["coverage"] == 2 / 7
    assert summary["outcomes"] == {"scored": 2, "direct_answer": 2, "decision_limit": 1, "error": 2}
    # main() writes the summary only after its drift checks accept the run.
    assert not (output / "summary.json").exists()
    configuration = json.loads((output / "configuration.json").read_text())
    assert configuration["max_decisions"] == 3
    assert configuration["model_selection"] == "fixture-model"
    runtime = json.loads((output / "runtime-0001.json").read_text())
    assert runtime["thread_id"] == rows[1]["thread_id"]
    assert len(runtime["runs"]) == 2
    assert runtime["runs"][0]["assembly"]["parameters"] == {"temperature": 0, "seed": 42}
    assert len(runtime["runs"][0]["checkpoint_sha256"]) == 64
    assert "private-provider-key" not in "".join(path.read_text(encoding="utf-8") for path in output.iterdir())


@pytest.mark.parametrize("failure", ["missing", "wrong_run", "http"])
def test_runtime_evidence_failures_are_not_scored(failure):
    def transport(request):
        if request.method == "GET":
            if failure == "http":
                return httpx.Response(503)
            proof = assembly("thread", "other" if failure == "wrong_run" else "run")
            return httpx.Response(200, json=[{"run_id": "run", "metadata": {} if failure == "missing" else {"deerflow_assembly_evidence": proof}}])
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"thread_id": "thread"})
        return httpx.Response(200, json={"messages": [{"type": "ai", "content": "answer"}]})

    runtime = []
    with httpx.Client(base_url="http://benchmark.test/api/", transport=httpx.MockTransport(transport)) as client:
        row = run.evaluate(run.Case("synthetic", "story", ["query"]), client, None, None, runtime=runtime)
    assert row.outcome == "error"
    assert row.thread_id == "thread"
    assert row.error
    if failure != "http":
        assert runtime[0]["run_id"] == "run"
        assert "assembly" not in runtime[0]


def test_runtime_artifacts_are_content_addressed_without_copying_secrets(tmp_path):
    path = tmp_path / "config.yaml"
    content = b"api_key: private-provider-key\n"
    path.write_bytes(content)
    expected = {"config": {"sha256": hashlib.sha256(content).hexdigest()}}
    assert run.runtime_artifacts([f"config={path}"]) == expected
    with pytest.raises(ValueError, match="unique NAME=PATH"):
        run.runtime_artifacts([f"config={path}", f"config={path}"])
    with pytest.raises(ValueError, match="NAME=PATH"):
        run.runtime_artifacts([str(path)])


def test_uncommitted_hash_covers_untracked_files(tmp_path):
    def git(*args):
        run.subprocess.run(["git", "-c", "user.name=bench", "-c", "user.email=bench@example.invalid", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    (tmp_path / "tracked.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-q", "-m", "init")
    nested = tmp_path / "pkg"
    nested.mkdir()
    assert run.uncommitted_sha256(nested) is None
    (tmp_path / "ignored.txt").write_text("local output\n")
    assert run.uncommitted_sha256(nested) is None
    # A new file outside the working directory still changes what runs, so it changes the hash.
    (tmp_path / "new_prompt.md").write_text("v1\n")
    first = run.uncommitted_sha256(nested)
    assert first is not None
    (tmp_path / "new_prompt.md").write_text("v2\n")
    assert run.uncommitted_sha256(nested) not in (None, first)


def test_uncommitted_hash_fingerprints_untracked_symlinks_without_following_them(tmp_path):
    def git(*args):
        run.subprocess.run(["git", "-c", "user.name=bench", "-c", "user.email=bench@example.invalid", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "tracked.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-q", "-m", "init")
    (tmp_path / "skill_dir").mkdir()
    try:
        (tmp_path / "linked_skill").symlink_to("skill_dir", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    first = run.uncommitted_sha256(tmp_path)
    assert first is not None
    (tmp_path / "linked_skill").unlink()
    (tmp_path / "linked_skill").symlink_to("missing", target_is_directory=False)
    dangling = run.uncommitted_sha256(tmp_path)
    assert dangling not in (None, first)
    # A regular file holding the link's target text must not fingerprint like the link.
    (tmp_path / "linked_skill").unlink()
    (tmp_path / "linked_skill").write_bytes(b"missing")
    assert run.uncommitted_sha256(tmp_path) not in (None, dangling)


def test_uncommitted_hash_records_nested_repositories_and_pipes_without_reading_them(tmp_path):
    def git(*args, cwd=tmp_path):
        run.subprocess.run(["git", "-c", "user.name=bench", "-c", "user.email=bench@example.invalid", *args], cwd=cwd, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / "tracked.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-q", "-m", "init")
    # Git lists an untracked nested repository as one "nested/" entry.
    nested = tmp_path / "nested"
    nested.mkdir()
    git("init", "-q", cwd=nested)
    (nested / "file.txt").write_text("inner\n")
    assert run.uncommitted_sha256(tmp_path) is not None
    if os.name != "nt":
        # Reading a pipe with no writer would block forever.
        os.mkfifo(tmp_path / "pipe")
        assert run.uncommitted_sha256(tmp_path) is not None


@pytest.mark.parametrize("change", [None, "snapshot", "worktree"])
def test_cli_records_deployment_configuration_and_rejects_snapshot_drift(tmp_path, monkeypatch, change):
    dataset = tmp_path / "synthetic.csv"
    dataset.write_bytes(b"UQV100Id,Backstory,Top 5 SpelledNormQueries\ns1,Synthetic need,query\n")
    artifact = tmp_path / "deployment.yaml"
    artifact.write_bytes(b"api_key: private-key\n")
    # A local extensions config resolves, but the remote Gateway does not load it.
    local_extensions = tmp_path / "extensions.json"
    local_extensions.write_bytes(b"{}\n")
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(local_extensions))
    output = tmp_path / "output"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark",
            "--dataset",
            str(dataset),
            "--gateway-revision",
            "deployed-revision",
            "--runtime-artifact",
            f"config={artifact}",
            "--output-dir",
            str(output),
            "--max-decisions",
            "2",
        ],
    )
    monkeypatch.setenv("DEERFLOW_BENCHMARK_URL", "http://benchmark.test/api")
    monkeypatch.setenv("DEERFLOW_BENCHMARK_TOKEN", "private-token")
    monkeypatch.setattr(run.semantic, "load_encoder", lambda: None)
    monkeypatch.setattr(run, "version", lambda package: "synthetic-version")
    worktree = {"diff": ""}

    def fake_git(command, **kwargs):
        if "ls-files" in command:
            return SimpleNamespace(stdout="")
        return SimpleNamespace(stdout=worktree["diff"] if "diff" in command else "runner-revision\n")

    monkeypatch.setattr(run.subprocess, "run", fake_git)

    def transport(request):
        assert request.headers["Authorization"] == "Bearer private-token"
        if request.method == "GET":
            return httpx.Response(200, json=[{"run_id": "run", "metadata": {"deerflow_assembly_evidence": assembly("thread", "run")}}])
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"thread_id": "thread"})
        if change == "snapshot":
            artifact.write_bytes(b"changed snapshot\n")
        elif change == "worktree":
            # A local edit mid-run does not change the code a remote Gateway already runs.
            worktree["diff"] = "edited prompt\n"
        return httpx.Response(200, json={"messages": [{"type": "human", "content": "Synthetic need"}, {"type": "ai", "content": "An answer"}]})

    client_type = httpx.Client
    monkeypatch.setattr(run.httpx, "Client", lambda **kwargs: client_type(**kwargs, transport=httpx.MockTransport(transport)))
    if change == "snapshot":
        with pytest.raises(ValueError, match="snapshots changed"):
            run.main()
    else:
        assert run.main() == 0
    # A rejected run leaves no summary for a later comparison to pick up.
    assert (output / "summary.json").exists() == (change != "snapshot")
    config = json.loads((output / "configuration.json").read_text())
    assert config["case_ids"] == ["s1"]
    assert config["max_decisions"] == 2
    assert config["provenance"]["gateway_revision"] == {"value": "deployed-revision", "source": "operator"}
    assert config["provenance"]["git_revision"] == "runner-revision"
    assert set(config["provenance"]["runtime_artifacts"]) == {"config"}
    assert "dataset_revision" not in config["provenance"]
    assert config["provenance"]["dataset_sha256"] == hashlib.sha256(dataset.read_bytes()).hexdigest()
    saved = "".join(path.read_text(encoding="utf-8") for path in output.iterdir())
    assert "private-key" not in saved
    assert "private-token" not in saved


def test_cli_hosts_gateway_in_process_by_default(tmp_path, monkeypatch):
    dataset = tmp_path / "synthetic.csv"
    scored = b"UQV100Id,Backstory,Top 5 SpelledNormQueries\ns1,Synthetic need,query\n"
    dataset.write_bytes(scored)
    config = tmp_path / "candidate.yaml"
    config.write_bytes(b"models: []\n")
    # The in-process Gateway honors this override, so provenance must hash it, not the repository default.
    extensions = tmp_path / "override-extensions.json"
    extensions.write_bytes(b'{"skills": {}}\n')
    monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(extensions))
    monkeypatch.setattr(run, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.delenv("DEERFLOW_BENCHMARK_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["benchmark", "--dataset", str(dataset), "--config", str(config), "--name", "candidate"])
    monkeypatch.setattr(run.semantic, "load_encoder", lambda: None)
    monkeypatch.setattr(run, "version", lambda package: "synthetic-version")
    monkeypatch.setattr(run, "remote_gateway", lambda url: pytest.fail("No URL means an in-process Gateway"))
    hosted = []

    def transport(request):
        assert "Authorization" not in request.headers
        if request.method == "GET":
            return httpx.Response(200, json=[{"run_id": "run", "metadata": {"deerflow_assembly_evidence": assembly("thread", "run")}}])
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"thread_id": "thread"})
        return httpx.Response(200, json={"messages": [{"type": "ai", "content": "An answer"}]})

    @contextmanager
    def fake_local_gateway(config_path, home):
        hosted.append((config_path, home))
        # A prepare.py rerun replaces the dated CSV while the Gateway starts.
        dataset.write_bytes(b"UQV100Id,Backstory,Top 5 SpelledNormQueries\ns1,Synthetic need,other|references\n")
        with httpx.Client(base_url="http://gateway.local/api/", transport=httpx.MockTransport(transport)) as client:
            yield client

    monkeypatch.setattr(run, "local_gateway", fake_local_gateway)
    assert run.main() == 0
    (output,) = (tmp_path / "runs").glob("*/run-*-candidate")
    assert hosted == [(config, output / "home")]
    provenance = json.loads((output / "summary.json").read_text())["provenance"]
    assert provenance["gateway"] == "in_process"
    assert provenance["runtime_artifacts"] == {
        "config": {"sha256": hashlib.sha256(b"models: []\n").hexdigest()},
        "extensions_config": {"sha256": hashlib.sha256(b'{"skills": {}}\n').hexdigest()},
    }
    # The hash and the scored references both come from the snapshot read before startup.
    assert provenance["dataset_sha256"] == hashlib.sha256(scored).hexdigest()
    with (output / "results.csv").open(encoding="utf-8", newline="") as file:
        assert [row["reference_count"] for row in csv.DictReader(file)] == ["1"]


@pytest.mark.parametrize("edit_during_startup", [False, True])
def test_cli_worktree_fingerprint_excludes_the_run_and_covers_gateway_startup(tmp_path, monkeypatch, edit_during_startup):
    repo = tmp_path / "repo"
    repo.mkdir()
    run.subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    prompt = repo / "prompt.md"
    prompt.write_text("v1\n", encoding="utf-8")
    original = run.uncommitted_sha256
    monkeypatch.setattr(run, "uncommitted_sha256", lambda: original(repo))
    dataset = tmp_path / "synthetic.csv"
    dataset.write_bytes(b"UQV100Id,Backstory,Top 5 SpelledNormQueries\ns1,Synthetic need,query\n")
    config = tmp_path / "config.yaml"
    config.write_bytes(b"models: []\n")
    # An output folder inside the checkout but outside the ignored runs/ folder.
    output = repo / "bench-out"
    monkeypatch.delenv("DEERFLOW_BENCHMARK_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["benchmark", "--dataset", str(dataset), "--config", str(config), "--output-dir", str(output)])
    monkeypatch.setattr(run.semantic, "load_encoder", lambda: None)
    monkeypatch.setattr(run, "version", lambda package: "synthetic-version")
    database = output / "home" / "data" / "deerflow.db"

    def transport(request):
        if request.method == "GET":
            return httpx.Response(200, json=[{"run_id": "run", "metadata": {"deerflow_assembly_evidence": assembly("thread", "run")}}])
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"thread_id": "thread"})
        database.write_bytes(b"checkpoint written during the run")
        return httpx.Response(200, json={"messages": [{"type": "ai", "content": "An answer"}]})

    @contextmanager
    def fake_local_gateway(config_path, home):
        # The real Gateway creates its database under the run's home before the first case.
        database.parent.mkdir(parents=True)
        database.write_bytes(b"empty database")
        if edit_during_startup:
            # Saved after the Gateway imported the old code, so the run used neither version consistently.
            prompt.write_text("v2\n", encoding="utf-8")
        with httpx.Client(base_url="http://gateway.local/api/", transport=httpx.MockTransport(transport)) as client:
            yield client

    monkeypatch.setattr(run, "local_gateway", fake_local_gateway)
    if edit_during_startup:
        with pytest.raises(ValueError, match="Working tree changed"):
            run.main()
    else:
        assert run.main() == 0
        provenance = json.loads((output / "summary.json").read_text())["provenance"]
        prompt.write_text("v1\n", encoding="utf-8")
        assert provenance["uncommitted_diff_sha256"] == original(repo)


def test_isolated_config_keeps_ownership_implied_by_an_env_selected_redis_bridge(tmp_path, monkeypatch):
    from deerflow.config.app_config import AppConfig

    monkeypatch.setenv("BRIDGE_TYPE", "redis")
    monkeypatch.setenv("BRIDGE_URL", "redis://env:6379/0")
    config = tmp_path / "config.yaml"
    config.write_text(
        "models: []\nsandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\nstream_bridge:\n  type: $BRIDGE_TYPE\n  redis_url: $BRIDGE_URL\n",
        encoding="utf-8",
    )
    private = tmp_path / "private"
    private.mkdir()
    loaded = AppConfig.from_file(str(gateway.isolated_config(config, tmp_path / "home", private)))
    assert loaded.stream_bridge.type == "memory"
    assert (loaded.sandbox.ownership.type, loaded.sandbox.ownership.redis_url) == ("redis", "redis://env:6379/0")


def test_cli_rejects_a_git_revision_that_changes_during_a_local_run(tmp_path, monkeypatch):
    dataset = tmp_path / "synthetic.csv"
    dataset.write_bytes(b"UQV100Id,Backstory,Top 5 SpelledNormQueries\ns1,Synthetic need,query\n")
    config = tmp_path / "config.yaml"
    config.write_bytes(b"models: []\n")
    output = tmp_path / "out"
    monkeypatch.delenv("DEERFLOW_BENCHMARK_URL", raising=False)
    monkeypatch.setattr(sys, "argv", ["benchmark", "--dataset", str(dataset), "--config", str(config), "--output-dir", str(output)])
    monkeypatch.setattr(run.semantic, "load_encoder", lambda: None)
    monkeypatch.setattr(run, "version", lambda package: "synthetic-version")
    monkeypatch.setattr(run, "uncommitted_sha256", lambda: "clean")
    heads = iter(["old-head", "new-head"])
    real_git = run.git
    monkeypatch.setattr(run, "git", lambda *args, **kwargs: next(heads) if args == ("rev-parse", "HEAD") else real_git(*args, **kwargs))

    def transport(request):
        if request.method == "GET":
            return httpx.Response(200, json=[{"run_id": "run", "metadata": {"deerflow_assembly_evidence": assembly("thread", "run")}}])
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"thread_id": "thread"})
        return httpx.Response(200, json={"messages": [{"type": "ai", "content": "An answer"}]})

    @contextmanager
    def fake_local_gateway(config_path, home):
        with httpx.Client(base_url="http://gateway.local/api/", transport=httpx.MockTransport(transport)) as client:
            yield client

    monkeypatch.setattr(run, "local_gateway", fake_local_gateway)
    with pytest.raises(ValueError, match="Git revision changed"):
        run.main()
    assert not (output / "summary.json").exists()


def test_runs_are_grouped_by_day_beside_the_dataset(tmp_path):
    now = run.datetime(2026, 11, 29, 9, 5, 7)
    assert run.run_directory(now, runs_dir=tmp_path) == tmp_path / "29-11-26" / "run-09-05-07"
    assert run.run_directory(now, "prompt-v2", tmp_path) == tmp_path / "29-11-26" / "run-09-05-07-prompt-v2"
    # The day folder is the same one prepare.py writes dataset/ into, and run folders never hide it.
    assert run.run_directory(now, runs_dir=tmp_path).parent == prepare.output_path(tmp_path, now.date()).parent.parent
    (tmp_path / "29-11-26" / "dataset").mkdir(parents=True)
    (tmp_path / "29-11-26" / "dataset" / run.DATASET_NAME).write_text("x")
    run.run_directory(now, runs_dir=tmp_path).mkdir()
    assert run.latest_dataset(tmp_path) == tmp_path / "29-11-26" / "dataset" / run.DATASET_NAME
    for bad in ("", "../x", "a/b", ".."):
        with pytest.raises(ValueError, match="plain folder name"):
            run.run_directory(now, bad, tmp_path)


def test_local_gateway_disables_auth_and_isolates_home_only_while_open(tmp_path, monkeypatch):
    import app.gateway.app as gateway_app

    seen = {}

    class FakeTestClient:
        def __init__(self, app, base_url):
            assert app is gateway_app.app
            seen.update(base_url=base_url, env={key: gateway.os.environ.get(key) for key in ("DEER_FLOW_AUTH_DISABLED", "DEER_FLOW_CONFIG_PATH", "DEER_FLOW_HOME")})
            seen.update(topology={key: gateway.os.environ.get(key) for key in ("DEER_FLOW_MULTI_INSTANCE", "GATEWAY_WORKERS", "WEB_CONCURRENCY")})
            path = Path(seen["env"]["DEER_FLOW_CONFIG_PATH"])
            seen.update(config_text=path.read_text(encoding="utf-8"), mode=path.stat().st_mode & 0o777, dir_mode=path.parent.stat().st_mode & 0o777)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("fastapi.testclient.TestClient", FakeTestClient)
    monkeypatch.delenv("DEER_FLOW_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("DEER_FLOW_MULTI_INSTANCE", "1")
    monkeypatch.setenv("GATEWAY_WORKERS", "4")
    config = tmp_path / "config.yaml"
    config.write_text("models: []\napi_key: literal-secret\n")
    home = tmp_path / "home"
    with gateway.local_gateway(config, home):
        pass
    assert seen["base_url"] == "http://gateway.local/api/"
    run_config = Path(seen["env"]["DEER_FLOW_CONFIG_PATH"])
    assert seen["env"] == {"DEER_FLOW_AUTH_DISABLED": "1", "DEER_FLOW_CONFIG_PATH": str(run_config), "DEER_FLOW_HOME": str(home.resolve())}
    # The shell's multi-instance declaration does not apply to the in-process Gateway, and is restored afterwards.
    assert seen["topology"] == {"DEER_FLOW_MULTI_INSTANCE": "", "GATEWAY_WORKERS": "", "WEB_CONCURRENCY": ""}
    assert (gateway.os.environ["DEER_FLOW_MULTI_INSTANCE"], gateway.os.environ["GATEWAY_WORKERS"]) == ("1", "4")
    assert "literal-secret" in seen["config_text"]
    # The credential-bearing copy stays out of the results directory and is gone after shutdown.
    assert home.resolve() not in run_config.resolve().parents
    assert not run_config.parent.exists()
    assert [path.name for path in home.rglob("*")] == []
    if os.name == "posix":
        assert (seen["mode"], seen["dir_mode"]) == (0o600, 0o700)
    assert "DEER_FLOW_AUTH_DISABLED" not in gateway.os.environ


def test_local_gateway_removes_the_runtime_config_when_the_run_fails(tmp_path, monkeypatch):
    seen = []

    class FailingTestClient:
        def __init__(self, app, base_url):
            seen.append(Path(gateway.os.environ["DEER_FLOW_CONFIG_PATH"]))

        def __enter__(self):
            raise RuntimeError("startup failed")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("fastapi.testclient.TestClient", FailingTestClient)
    config = tmp_path / "config.yaml"
    config.write_text("models: []\n")
    with pytest.raises(RuntimeError, match="startup failed"):
        with gateway.local_gateway(config, tmp_path / "home"):
            pass
    assert seen and not seen[0].parent.exists()


def test_local_gateway_runs_get_separate_databases_from_the_real_config_loader(tmp_path, monkeypatch):
    from app.channels.service import enabled_transport_providers
    from deerflow.config.app_config import AppConfig

    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text(
        "models: []\n"
        "sandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\n"
        "database:\n  backend: postgres\n  postgres_url: postgresql://u:p@db/deerflow\n  sqlite_dir: .deer-flow/data\n  echo_sql: true\n"
        "  checkpoint_cache:\n    type: redis\n    redis_url: redis://shared:6379/0\n    max_entries: 7\n"
        "stream_bridge:\n  type: redis\n  redis_url: redis://shared:6379/0\n  queue_maxsize: 9\n"
        "deployment:\n  multi_instance: true\n"
        "scheduler:\n  enabled: true\n  tool_enabled: true\n  multi_instance: true\n"
        "skill_evolution:\n  enabled: true\n"
        "checkpointer:\n  type: sqlite\n  connection_string: .deer-flow/checkpoints.db\n"
        "memory:\n  enabled: true\n  injection_enabled: true\n"
        "channels:\n  telegram:\n    enabled: true\n    bot_token: synthetic-token\n"
        "channel_connections:\n  enabled: true\n  telegram:\n    enabled: true\n",
        encoding="utf-8",
    )
    paths = []
    for name in ("baseline", "candidate"):
        home = tmp_path / name / "home"
        home.mkdir(parents=True)
        private = tmp_path / name / "private"
        private.mkdir()
        loaded = AppConfig.from_file(str(gateway.isolated_config(config, home, private)))
        assert loaded.database.backend == "sqlite"
        assert loaded.database.postgres_url == ""
        assert loaded.database.echo_sql is True
        assert loaded.checkpointer is None
        # Cases must not recall earlier backstories through memory.
        assert loaded.memory.enabled is False
        assert loaded.memory.injection_enabled is True
        # The lifespan would otherwise start a second poller for a configured bot.
        assert enabled_transport_providers(loaded) == []
        # Agent-written skills would otherwise carry into later cases through the ignored skills folder.
        assert loaded.skill_evolution.enabled is False
        assert (loaded.scheduler.enabled, loaded.scheduler.tool_enabled) == (False, False)
        # The Gateway rejects scheduler.multi_instance on SQLite even when the scheduler is off.
        assert loaded.scheduler.multi_instance is False
        # One in-process instance: no shared Redis state, no multi-instance startup gate.
        assert loaded.deployment.multi_instance is False
        assert (loaded.stream_bridge.type, loaded.stream_bridge.redis_url, loaded.stream_bridge.queue_maxsize) == ("memory", None, 9)
        assert (loaded.database.checkpoint_cache.type, loaded.database.checkpoint_cache.redis_url, loaded.database.checkpoint_cache.max_entries) == ("memory", None, 7)
        # Ownership the Redis bridge implied stays Redis, so the live Gateway's sandboxes stay protected.
        assert (loaded.sandbox.ownership.type, loaded.sandbox.ownership.redis_url) == ("redis", "redis://shared:6379/0")
        paths.append(loaded.database.sqlite_path)
    assert paths == [str((tmp_path / name / "home" / "data" / "deerflow.db").resolve()) for name in ("baseline", "candidate")]
    assert str(tmp_path / ".deer-flow") not in " ".join(paths)
    assert "postgres_url" in config.read_text(encoding="utf-8")


def _uqv_tsv(rows):
    header = "UQV100Id\tTRECTopicNumber\tBackstory\tSpelledNormQuery\tNormQuery"
    lines = [header] + [f"{i}\t1\t{b}\t{q}\tx" for i, b, q in rows]
    return ("\ufeff" + "\n".join(lines) + "\n").encode("utf-8")


def _pin_prepare(monkeypatch, tmp_path, body, today=None):
    monkeypatch.setattr(prepare, "EXPECTED_SHA256", hashlib.sha256(body).hexdigest())
    monkeypatch.setattr(prepare, "RUNS_DIR", tmp_path / "runs")
    source = tmp_path / "in.tsv"
    source.write_bytes(body)
    return source


def test_prepare_rejects_wrong_file_before_parsing(tmp_path, monkeypatch, capsys):
    source = _pin_prepare(monkeypatch, tmp_path, _uqv_tsv([("U1", "b", "a")]))
    source.write_bytes(b"not the pinned file\n")
    assert prepare.main(["--input", str(source)]) == 1
    assert "not the pinned UQV100 file" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


def test_prepare_requires_caller_supplied_input(tmp_path, monkeypatch):
    monkeypatch.setattr(prepare, "RUNS_DIR", tmp_path / "runs")
    with pytest.raises(SystemExit):
        prepare.main([])
    assert not (tmp_path / "runs").exists()


def test_prepare_deduplicates_normalized_queries_and_keeps_top_five(tmp_path, monkeypatch):
    rows = [("U1", "story", q) for q in ["Cheap  Pi", "cheap pi", "buy pi", "buy pi", "buy pi", "a", "b", "c", "d", "e"]]
    body = _uqv_tsv(rows)
    source = _pin_prepare(monkeypatch, tmp_path, body)
    derived = prepare.derive(prepare.read_verified(source, prepare.EXPECTED_SHA256))
    assert derived == [{"UQV100Id": "U1", "Backstory": "story", "Top 5 SpelledNormQueries": "buy pi|cheap pi|a|b|c"}]


def test_prepare_writes_pipe_joined_deterministic_csv_in_dated_dir(tmp_path, monkeypatch):
    body = _uqv_tsv([("U1", "one", "x y"), ("U1", "one", "z"), ("U2", "two", "q")])
    source = _pin_prepare(monkeypatch, tmp_path, body)
    assert prepare.main(["--input", str(source)]) == 0
    out = prepare.output_path(tmp_path / "runs")
    first = out.read_bytes()
    assert out.parent.name == "dataset"
    assert first.decode() == "UQV100Id,Backstory,Top 5 SpelledNormQueries\nU1,one,x y|z\nU2,two,q\n"
    assert prepare.main(["--input", str(source)]) == 0
    assert out.read_bytes() == first
