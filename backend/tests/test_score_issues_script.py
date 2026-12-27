"""Exercise the triage script through HTTP responses, reports and gh boundaries."""

from __future__ import annotations

import concurrent.futures
import html
import http.client
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "score_issues.py"


@pytest.fixture
def script_path(tmp_path):
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    (root / ".github").mkdir()
    shutil.copy(REPO_ROOT / ".github" / "labels.yml", root / ".github" / "labels.yml")
    script = root / "scripts" / "score_issues.py"
    shutil.copy(SCRIPT_PATH, script)
    return script


@pytest.fixture
def scorer(script_path):
    spec = importlib.util.spec_from_file_location("score_issues", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def issue():
    return {"number": 42, "title": "工具调用失败", "body": "切换模型后，已有任务无法继续。", "url": "https://github.com/bytedance/deer-flow/issues/42", "labels": []}


@pytest.fixture
def facts():
    return {
        "trigger_quote": ["切换模型后"],
        "impact_quote": ["已有任务无法继续"],
        "kind": "bug",
        "area": "backend",
        "extension_hook": "",
        "priority": "P2",
        "route": "fix",
        "reason_zh": "切换模型后已有任务无法继续，属于实际工作流故障。",
    }


def response(facts, *, status="completed"):
    return {"status": status, "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(facts, ensure_ascii=False)}]}], "usage": {"input_tokens": 1100, "output_tokens": 1300, "total_tokens": 2400}}


@pytest.fixture
def transport(scorer, monkeypatch):
    calls = []

    def install(raw):
        def urlopen(request, **kwargs):
            calls.append((request, json.loads(request.data)))
            return io.BytesIO(json.dumps(raw).encode("utf-8"))

        monkeypatch.setattr(scorer.urllib.request, "urlopen", urlopen)
        return calls

    return install


def test_medium_uses_one_structured_call_full_body_and_no_author_or_labels(scorer, transport, issue, facts):
    issue.update(body="x" * 9000 + "\n切换模型后，已有任务无法继续。", author={"login": "not-model-input"}, labels=[{"name": "P0"}])
    calls = transport(response(facts))
    result = scorer.evaluate_issue(issue, api_key="test-key")
    assert len(calls) == 1
    request, payload = calls[0]
    assert request.full_url == "https://api.openai.com/v1/responses"
    assert payload["model"] == "gpt-6.1-terra"
    assert payload["reasoning"] == {"effort": "medium"}
    assert payload["store"] is False
    assert payload["max_output_tokens"] == 6500
    assert payload["text"]["format"]["strict"] is True
    assert len(payload["text"]["format"]["schema"]["required"]) == 8
    assert json.loads(payload["input"][1]["content"]) == {"title": issue["title"], "body": issue["body"]}
    assert result["llm"] == facts
    assert result["usage"]["total_tokens"] == 2400
    assert result["scoring"]["priority"] == "P2"
    assert result["scoring"]["needs_review"] is False
    assert result["scoring"]["suggested_labels"] == ["bug", "area:backend", "P2"]


@pytest.mark.parametrize("route", ["assign", "design", "extension", "governance"])
def test_priority_is_independent_of_routing(scorer, transport, issue, facts, route):
    facts.update(kind="governance" if route == "governance" else "feature", priority="P1", route=route, extension_hook="MCP" if route == "extension" else "")
    transport(response(facts))
    result = scorer.evaluate_issue(issue, api_key="test-key")
    assert result["scoring"]["priority"] == "P1"
    assert result["scoring"]["route"] == route
    assert not result["scoring"]["needs_review"]
    assert "total_score" not in result["scoring"]
    assert "extension:provision-approved" not in result["scoring"]["suggested_labels"]


@pytest.mark.parametrize(
    ("updates", "error"),
    [
        ({"trigger_quote": ["a paraphrase"]}, "连续原文子串"),
        ({"impact_quote": []}, "缺少实际后果"),
        ({"impact_quote": ["\n"]}, "非空白"),
        ({"impact_quote": ["失败\n切换模型"]}, "连续原文子串"),
        ({"impact_quote": ["x" * 161]}, "1–160"),
        ({"impact_quote": ["工具调用失败"] * 3}, "最多两段"),
        ({"trigger_quote": "切换模型后"}, "最多两段"),
        ({"trigger_quote": [None]}, "字符串"),
        ({"priority": []}, "无效枚举"),
        ({"route": "extension"}, "extension_hook"),
        ({"route": "extension", "extension_hook": "imaginary_hook"}, "无效枚举"),
        ({"extension_hook": "MCP"}, "extension_hook"),
        ({"priority": "Not-Applicable"}, "pr_review"),
        ({"route": "pr_review"}, "Not-Applicable"),
        ({"kind": "unknown"}, "无法识别诉求"),
        ({"reason_zh": []}, "缺少判断理由"),
        ({"extra": "field"}, "额外字段"),
    ],
)
def test_invalid_results_remain_visible_without_labels_or_repair_calls(scorer, transport, issue, facts, updates, error):
    facts.update(updates)
    calls = transport(response(facts))
    result = scorer.evaluate_issue(issue, api_key="test-key")
    assert len(calls) == 1
    assert result["llm"] == facts
    assert result["scoring"]["needs_review"]
    assert result["scoring"]["suggested_labels"] == []
    report = scorer.render_markdown_report([result])
    assert "需人工复核" in report
    assert error in html.unescape(report)
    assert "工具调用失败" in report


@pytest.mark.parametrize("bad", [None, [], "text", {"priority": "P1"}])
def test_malformed_assessment_is_reported_not_dropped(scorer, transport, issue, bad):
    calls = transport(response(bad))
    result = scorer.evaluate_issue(issue, api_key="test-key")
    assert len(calls) == 1
    assert result["scoring"]["needs_review"]
    assert result["scoring"]["suggested_labels"] == []
    assert "工具调用失败" in scorer.render_markdown_report([result])


@pytest.mark.parametrize(("priority", "route", "kind"), [("Needs-Info", "needs_info", "unknown"), ("Not-Applicable", "pr_review", "bug")])
def test_nonordinal_priorities_remain_distinct_and_unlabeled(scorer, transport, issue, facts, priority, route, kind):
    facts.update(priority=priority, route=route, kind=kind, trigger_quote=[], impact_quote=[])
    transport(response(facts))
    result = scorer.evaluate_issue(issue, api_key="test-key")
    assert result["scoring"]["priority"] == priority
    assert result["scoring"]["suggested_labels"] == []
    assert not result["scoring"]["needs_review"]
    assert priority in scorer.render_markdown_report([result])


@pytest.mark.parametrize(
    "raw", [response({}, status="incomplete"), {"status": "completed", "output": [{"content": [{"type": "refusal", "refusal": "no"}]}]}, {"status": "completed", "output": [{"content": [{"type": "output_text", "text": "not json"}]}]}, []]
)
def test_incomplete_refused_or_invalid_response_never_becomes_a_priority(scorer, transport, issue, raw):
    calls = transport(raw)
    result = scorer.evaluate_issue(issue, api_key="test-key")
    assert len(calls) == 1
    assert result["scoring"]["priority"] == "Needs-Info"
    assert result["scoring"]["needs_review"]
    assert not result["scoring"]["suggested_labels"]


@pytest.mark.parametrize("model", ["gpt-6.1-terra", "gpt-4o-mini"])
def test_chat_completions_compatibility(scorer, transport, issue, facts, model):
    calls = transport({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(facts)}}], "usage": {"total_tokens": 123}})
    result = scorer.evaluate_issue(issue, api_key="test-key", base_url="https://proxy.example/v1/chat/completions", api_format="chat-completions", model=model, reasoning_effort="high")
    request, payload = calls[0]
    assert request.full_url == "https://proxy.example/v1/chat/completions"
    assert payload["response_format"]["json_schema"]["strict"]
    if model == "gpt-6.1-terra":
        assert payload["reasoning_effort"] == "high"
        assert payload["max_completion_tokens"] == 6500
        assert "max_tokens" not in payload
    else:
        assert "reasoning_effort" not in payload
        assert payload["max_tokens"] == 6500
    assert not result["scoring"]["needs_review"]


@pytest.mark.parametrize(
    ("base_url", "api_format", "expected_url"),
    [
        ("https://proxy.example/", "responses", "https://proxy.example/v1/responses"),
        ("https://proxy.example/v1/", "responses", "https://proxy.example/v1/responses"),
        ("https://proxy.example/v1beta/openai/", "chat-completions", "https://proxy.example/v1beta/openai/chat/completions"),
        ("https://proxy.example/api/v2", "responses", "https://proxy.example/api/v2/responses"),
        ("https://proxy.example/api/v2/responses", "responses", "https://proxy.example/api/v2/responses"),
        ("https://proxy.example/v1beta/openai/chat/completions", "chat-completions", "https://proxy.example/v1beta/openai/chat/completions"),
        ("https://proxy.example/responses", "responses", "https://proxy.example/responses"),
        ("https://proxy.example/v1/chat/completions", "responses", "https://proxy.example/v1/responses"),
        ("https://proxy.example/api/v2?api-version=2", "responses", "https://proxy.example/api/v2/responses?api-version=2"),
    ],
)
def test_request_preserves_configured_api_base_path(scorer, transport, issue, base_url, api_format, expected_url):
    calls = transport({})

    scorer.call_llm_evaluator(issue, api_key="test-key", base_url=base_url, model="test-model", api_format=api_format)

    assert len(calls) == 1
    assert calls[0][0].full_url == expected_url


@pytest.mark.parametrize(("status", "expected_calls"), [(401, 1), (429, 3), (503, 3)])
def test_transport_retries_are_bounded_and_errors_redact_credentials(scorer, monkeypatch, issue, status, expected_calls):
    calls = []

    def fail(request, **kwargs):
        calls.append(request)
        raise urllib.error.HTTPError(request.full_url, status, "test-secret-key", {}, io.BytesIO(b"test-secret-key"))

    monkeypatch.setattr(scorer.urllib.request, "urlopen", fail)
    monkeypatch.setattr(scorer.time, "sleep", lambda _: None)
    result = scorer.evaluate_issue(issue, api_key="test-secret-key")
    assert len(calls) == expected_calls
    assert str(status) in result["scoring"]["validation_errors"][0]
    assert "test-secret-key" not in json.dumps(result)
    assert result["scoring"]["needs_review"]


def test_report_keeps_quotes_but_escapes_issue_markup(scorer, transport, issue, facts):
    quote = "<script> | [link](https://example.com)\n下一行"
    issue["body"] += quote
    facts["impact_quote"] = [quote]
    transport(response(facts))
    result = scorer.evaluate_issue(issue, api_key="test-key")
    report = scorer.render_markdown_report([result])
    assert result["llm"]["impact_quote"] == [quote]
    assert "<script>" not in report
    assert "&lt;script&gt; &#124; &#91;link&#93;" in report
    assert "<br>下一行" in report
    assert report.splitlines()[-1].count("|") == 12


def test_evidence_accepts_a_multiline_quote_within_the_body(scorer, transport, issue, facts):
    issue["body"] = "切换模型后\n已有任务无法继续"
    facts["trigger_quote"] = ["工具调用失败"]
    facts["impact_quote"] = [issue["body"]]
    transport(response(facts))
    result = scorer.evaluate_issue(issue, api_key="test-key")
    assert not result["scoring"]["needs_review"]
    assert result["llm"]["impact_quote"] == [issue["body"]]


def test_report_links_only_validated_issue_numbers_and_escapes_free_text(scorer, transport, issue, facts):
    issue["number"] = "42]|![badge](https://example.com/badge)"
    facts["reason_zh"] = "说明 | ![badge](https://example.com/badge)"
    transport(response(facts))
    report = scorer.render_markdown_report([scorer.evaluate_issue(issue, api_key="test-key")])
    assert "| ![badge]" not in report
    assert "![badge]" not in report
    assert "https://github.com/bytedance/deer-flow/issues/42" not in report
    assert report.splitlines()[-1].count("|") == 12


def test_cli_offline_preview_under_ascii_stdout_never_labels(script_path, tmp_path, issue):
    input_file = tmp_path / "issues.json"
    output_file = tmp_path / "results.json"
    input_file.write_text(json.dumps([issue], ensure_ascii=False), encoding="utf-8-sig")
    result = subprocess.run(
        [sys.executable, str(script_path), "--input-json", str(input_file), "--output-json", str(output_file), "--repo", "bytedance/deer-flow", "--offline", "--dry-run"],
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "需人工复核" in result.stdout.decode("utf-8")
    assert b"gh issue edit" not in result.stdout
    assert "跳过标签写入" in result.stderr.decode("utf-8")
    parsed = json.loads(output_file.read_text(encoding="utf-8"))
    assert parsed[0]["scoring"]["priority"] == "Needs-Info"
    assert parsed[0]["scoring"]["needs_review"]


@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("live_labels", [["P0"], ["p1"], []])
def test_cli_apply_preserves_live_priority_and_skips_invalid_evidence(scorer, transport, monkeypatch, tmp_path, issue, facts, live_labels, valid):
    if not valid:
        facts["trigger_quote"] = ["invented evidence"]
    calls = transport(response(facts))
    input_file = tmp_path / "issues.json"
    output_file = tmp_path / "results.json"
    input_file.write_text(json.dumps(issue), encoding="utf-8")
    gh_calls = []

    def gh(cmd, **kwargs):
        gh_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"title": issue["title"], "body": issue["body"], "labels": [{"name": label} for label in live_labels]}), "")

    monkeypatch.setattr(scorer.subprocess, "run", gh)
    assert scorer.main(["--repo", "bytedance/deer-flow", "--input-json", str(input_file), "--api-key", "test-key", "--output-json", str(output_file), "--apply-labels"]) == (0 if valid else 1)
    assert len(calls) == 1
    if valid:
        assert gh_calls == [["gh", "issue", "view", issue["url"], "--json", "title,body,labels"], ["gh", "issue", "edit", issue["url"], "--add-label", "bug,area:backend" + ("" if live_labels else ",P2")]]
    else:
        assert gh_calls == []
    scoring = json.loads(output_file.read_text())[0]["scoring"]
    assert scoring["needs_review"] is not valid
    assert scoring["evaluation_failed"] is not valid


@pytest.mark.parametrize(("edited_field", "priority"), [("title", "P1"), ("body", "P3")])
def test_label_apply_skips_stale_text_and_continues_batch(scorer, transport, monkeypatch, tmp_path, issue, facts, capsys, edited_field, priority):
    source = tmp_path / "issues.json"
    other = {**issue, "number": 43, "url": issue["url"].removesuffix("42") + "43"}
    source.write_text(json.dumps([issue, other]), encoding="utf-8")
    transport(response({**facts, "priority": priority}))
    gh_calls = []

    def gh_fixture(cmd, **kwargs):
        gh_calls.append(cmd)
        live = {"title": issue["title"], "body": issue["body"], "labels": []}
        if cmd[3] == issue["url"]:
            live[edited_field] = "Changed on GitHub"
        return subprocess.CompletedProcess(cmd, 0, json.dumps(live), "")

    monkeypatch.setattr(scorer.subprocess, "run", gh_fixture)
    assert scorer.main(["--repo", "bytedance/deer-flow", "--input-json", str(source), "--api-key", "test-key", "--apply-labels"]) == 1
    assert [(cmd[2], cmd[3]) for cmd in gh_calls] == [("view", issue["url"]), ("view", other["url"]), ("edit", other["url"])]
    assert "在线标题或正文与评分时使用的内容不一致" in capsys.readouterr().err


def test_empty_label_catalog_never_invents_labels(scorer, transport, issue, facts):
    transport(response(facts))
    assert scorer.evaluate_issue(issue, api_key="test-key", declared_labels=set())["scoring"]["suggested_labels"] == []


def test_missing_key_requires_explicit_offline_preview(scorer, monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TRIAGE_LLM_API_KEY", raising=False)
    assert scorer.main([]) == 1
    assert "Missing API key" in capsys.readouterr().err


@pytest.mark.parametrize("label_mode", ["--dry-run", "--apply-labels"])
def test_export_single_issue_limits_assessments_and_labels(scorer, transport, monkeypatch, tmp_path, issue, facts, capsys, label_mode):
    monkeypatch.delenv("GH_HOST", raising=False)
    source = tmp_path / "issues.json"
    output = tmp_path / "results.json"
    issue = {**issue, "url": "https://github.com/example/project/issues/42"}
    other = {**issue, "number": 43, "url": "https://github.com/another/project/issues/43", "title": "另一个问题"}
    source.write_text(json.dumps([other, issue]), encoding="utf-8")
    calls = transport(response(facts))
    gh_calls = []

    def fake_gh(cmd, **kwargs):
        gh_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"title": issue["title"], "body": issue["body"], "labels": []}), "")

    monkeypatch.setattr(scorer.subprocess, "run", fake_gh)
    assert scorer.main(["--input-json", str(source), "--issue", "42", "--repo", "example/project", "--api-key", "test-key", "--output-json", str(output), label_mode]) == 0
    assert [row["number"] for row in json.loads(output.read_text(encoding="utf-8"))] == [42]
    assert [json.loads(payload["input"][1]["content"])["title"] for _, payload in calls] == [issue["title"]]
    if label_mode == "--dry-run":
        commands = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[dry-run]")]
        assert len(commands) == 1 and issue["url"] in commands[0]
        assert gh_calls == []
    else:
        assert gh_calls == [["gh", "issue", "view", issue["url"], "--json", "title,body,labels"], ["gh", "issue", "edit", issue["url"], "--add-label", "bug,area:backend,P2"]]


@pytest.mark.parametrize(("number", "error"), [(43, "URL does not match --repo example/project"), (42, "appears more than once in the JSON export")])
def test_export_single_issue_rejects_mismatched_or_ambiguous_label_targets(scorer, transport, monkeypatch, tmp_path, issue, facts, capsys, number, error):
    monkeypatch.delenv("GH_HOST", raising=False)
    source = tmp_path / "issues.json"
    selected = {**issue, "url": "https://github.com/example/project/issues/42"}
    other = {**issue, "number": number, "url": f"https://github.com/another/project/issues/{number}"}
    source.write_text(json.dumps([selected, other]), encoding="utf-8")
    calls = transport(response(facts))

    assert scorer.main(["--input-json", str(source), "--issue", str(number), "--repo", "example/project", "--api-key", "test-key", "--dry-run"]) == 1
    captured = capsys.readouterr()
    assert f"Issue #{number} {error}" in captured.err
    assert "[dry-run]" not in captured.out
    assert calls == []


@pytest.mark.parametrize(("numbers", "error"), [([43], "was not found"), ([42, 42], "appears more than once")])
def test_export_single_issue_requires_one_matching_record(scorer, transport, tmp_path, issue, facts, capsys, numbers, error):
    source = tmp_path / "issues.json"
    source.write_text(json.dumps([{**issue, "number": number} for number in numbers]), encoding="utf-8")
    calls = transport(response(facts))
    assert scorer.main(["--input-json", str(source), "--issue", "42", "--api-key", "test-key"]) == 1
    assert "Issue #42" in (stderr := capsys.readouterr().err)
    assert error in stderr
    assert calls == []


@pytest.mark.parametrize("same_repository", [True, False])
def test_export_detects_duplicates_by_repository_before_scoring(scorer, transport, tmp_path, issue, facts, capsys, same_repository):
    source = tmp_path / "issues.json"
    scope = "GITHUB.COM/ByteDance/Deer-Flow" if same_repository else "github.com/other/deer-flow"
    other = {**issue, "url": f"https://{scope}/issues/42"}
    source.write_text(json.dumps([issue, other]), encoding="utf-8")
    calls = transport(response(facts))
    assert scorer.main(["--input-json", str(source), "--api-key", "test-key"]) == (1 if same_repository else 0)
    assert len(calls) == (0 if same_repository else 2)
    if same_repository:
        assert "appears more than once" in capsys.readouterr().err


@pytest.mark.parametrize("suffix", ["#issuecomment-123", "?foo=1", "?foo=1#issuecomment-123"])
@pytest.mark.parametrize("repo_args", [[], ["--repo", "other/default"]], ids=["no-repo", "repo-fallback"])
def test_export_rejects_duplicate_issue_links_with_query_or_fragment(scorer, transport, tmp_path, issue, facts, capsys, suffix, repo_args):
    source = tmp_path / "issues.json"
    other = {**issue, "url": f"HTTPS://GITHUB.COM/ByteDance/Deer-Flow/issues/42{suffix}"}
    source.write_text(json.dumps([issue, other]), encoding="utf-8")
    calls = transport(response(facts))

    assert scorer.main(["--input-json", str(source), "--api-key", "test-key", *repo_args]) == 1
    assert calls == []
    assert "Issue #42 appears more than once" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("other_url", "repo_args"),
    [
        ("https://github.com/other/deer-flow/issues/42?foo=1", ["--repo", "github.com/bytedance/deer-flow"]),
        ("https://github.example/bytedance/deer-flow/issues/42#issuecomment-123", ["--repo", "github.com/bytedance/deer-flow"]),
        ("http://github.com/bytedance/deer-flow/issues/42#issuecomment-123", []),
        ("https://user@github.com/bytedance/deer-flow/issues/42?foo=1", []),
        ("https://github.com:443/bytedance/deer-flow/issues/42#issuecomment-123", []),
        ("https://github.com:444/bytedance/deer-flow/issues/42?foo=1", []),
        ("https://github.com/bytedance/deer-flow/issues/42/#issuecomment-123", []),
        ("https://github.com/bytedance/deer-flow/issues/42/comments?foo=1", []),
        ("https://github.com/bytedance/deer-flow/pull/42#issuecomment-123", []),
    ],
)
def test_export_preserves_distinct_repository_scopes(scorer, transport, tmp_path, issue, facts, other_url, repo_args):
    source, output = tmp_path / "issues.json", tmp_path / "results.json"
    source.write_text(json.dumps([issue, {**issue, "url": other_url}]), encoding="utf-8")
    calls = transport(response(facts))

    assert scorer.main(["--input-json", str(source), "--output-json", str(output), "--api-key", "test-key", *repo_args]) == 0
    assert len(calls) == 2
    assert {row["url"] for row in json.loads(output.read_text(encoding="utf-8"))} == {issue["url"], other_url}


@pytest.mark.parametrize("outcome", ["valid", "invalid", "worker-error"])
def test_report_order_is_independent_of_worker_completion_order(scorer, monkeypatch, tmp_path, issue, facts, capsys, outcome):
    source, output, report = [tmp_path / name for name in ("issues.json", "results.json", "report.md")]
    items = [
        {**issue, "title": "First issue"},
        {**issue, "title": "Second issue", "url": "https://github.com/another/deer-flow/issues/42"},
    ]
    if outcome == "worker-error":
        items[1].update(number=43, url="https://github.com/another/deer-flow/issues/43")
        items.append({**issue, "number": 44, "title": "Successful issue", "url": "https://github.com/another/deer-flow/issues/44"})
    elif outcome == "invalid":
        items[1]["url"] = None
    source.write_text(json.dumps(items), encoding="utf-8")
    calls = []

    def urlopen(request, **kwargs):
        title = json.loads(json.loads(request.data)["input"][1]["content"])["title"]
        calls.append(title)
        if outcome == "worker-error" and title != "Successful issue":
            raise ConnectionResetError()
        assessment = {"priority": []} if outcome == "invalid" else facts
        return io.BytesIO(json.dumps(response(assessment)).encode("utf-8"))

    def completed(futures):
        ordered = list(futures)
        for future in reversed(ordered) if reverse else ordered:
            assert concurrent.futures.wait([future], timeout=10).done
            yield future

    monkeypatch.setattr(scorer.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(scorer.concurrent.futures, "as_completed", completed)
    args = ["--input-json", str(source), "--api-key", "test-key", "--output-json", str(output), "--output-md", str(report)]
    reports = []
    for reverse in (False, True):
        calls.clear()
        assert scorer.main(args) == int(outcome != "valid")
        assert sorted(calls) == sorted(item["title"] for item in items)
        reports.append((json.loads(output.read_text(encoding="utf-8")), report.read_text(encoding="utf-8"), capsys.readouterr().err))

    rows, markdown, stderr = reports[0]
    assert [row["title"] for row in rows] == (["Successful issue", "First issue", "Second issue"] if outcome == "worker-error" else ["First issue", "Second issue"])
    if outcome == "valid":
        assert f"| 1 | [#42]({items[0]['url']}) First issue |" in markdown
        assert f"| 2 | [#42]({items[1]['url']}) Second issue |" in markdown
    elif outcome == "worker-error":
        assert "Error evaluating issues: #42, #43" in stderr
    else:
        assert [row["scoring"]["needs_review"] for row in rows] == [True, True]
        assert markdown.count("| — | ") == 2
    assert reports[1] == reports[0]


def test_only_valid_assessments_are_ranked(scorer, monkeypatch, tmp_path, issue, facts):
    source, output, report = [tmp_path / name for name in ("issues.json", "results.json", "report.md")]
    verified = {**issue, "title": "Verified", "number": 43, "url": issue["url"].removesuffix("42") + "43"}
    source.write_text(json.dumps([issue, verified]), encoding="utf-8")

    def urlopen(request, **kwargs):
        title = json.loads(json.loads(request.data)["input"][1]["content"])["title"]
        assessment = {**facts, "priority": "P1"} if title == "Verified" else {**facts, "priority": "P0", "impact_quote": ["Invented evidence"]}
        return io.BytesIO(json.dumps(response(assessment)).encode("utf-8"))

    monkeypatch.setattr(scorer.urllib.request, "urlopen", urlopen)
    assert scorer.main(["--input-json", str(source), "--api-key", "test-key", "--output-json", str(output), "--output-md", str(report)]) == 0
    rows = json.loads(output.read_text(encoding="utf-8"))
    assert [(row["number"], row["scoring"]["needs_review"]) for row in rows] == [(43, False), (42, True)]
    ranked, review = report.read_text(encoding="utf-8").split("## 待人工复核")
    assert "| 1 | [#43]" in ranked and "[#42]" not in ranked
    assert "| — | [#42]" in review and "[#43]" not in review


@pytest.mark.parametrize("all_invalid", [True, False])
def test_report_exit_status_counts_only_valid_assessments(scorer, monkeypatch, tmp_path, issue, facts, capsys, all_invalid):
    source, output, report = [tmp_path / name for name in ("issues.json", "results.json", "report.md")]
    other = {**issue, "number": 43, "title": "另一个问题"}
    source.write_text(json.dumps([issue, other]), encoding="utf-8")
    usable = {**facts, "kind": "unknown", "priority": "Needs-Info", "route": "needs_info", "impact_quote": []}

    def urlopen(request, **kwargs):
        title = json.loads(json.loads(request.data)["input"][1]["content"])["title"]
        answer = {} if all_invalid or title == other["title"] else usable
        return io.BytesIO(json.dumps(response(answer)).encode("utf-8"))

    monkeypatch.setattr(scorer.urllib.request, "urlopen", urlopen)
    assert scorer.main(["--input-json", str(source), "--api-key", "test-key", "--output-json", str(output), "--output-md", str(report)]) == (1 if all_invalid else 0)
    rows = {row["number"]: row for row in json.loads(output.read_text(encoding="utf-8"))}
    assert rows[42]["scoring"]["evaluation_failed"] is all_invalid
    assert rows[43]["llm"] == {}
    assert rows[43]["scoring"]["evaluation_failed"]
    assert rows[43]["scoring"]["suggested_labels"] == []
    assert "另一个问题" in report.read_text(encoding="utf-8")
    stderr = capsys.readouterr().err
    if all_invalid:
        assert "#42" in stderr and "#43" in stderr


@pytest.mark.parametrize("with_json", [True, False])
def test_report_keeps_both_rows_when_a_model_reason_contains_a_lone_surrogate(scorer, monkeypatch, tmp_path, issue, facts, capsys, with_json):
    source, output, report = [tmp_path / name for name in ("issues.json", "results.json", "report.md")]
    other = {**issue, "number": 43, "title": "另一个问题"}
    source.write_text(json.dumps([issue, other]), encoding="utf-8")
    valid = {**facts, "reason_zh": "有效理由 🌱"}
    invalid = {**facts, "reason_zh": "无效字符 \ud800"}

    def urlopen(request, **kwargs):
        title = json.loads(json.loads(request.data)["input"][1]["content"])["title"]
        answer = invalid if title == other["title"] else valid
        return io.BytesIO(json.dumps(response(answer)).encode("utf-8"))

    monkeypatch.setattr(scorer.urllib.request, "urlopen", urlopen)
    args = ["--input-json", str(source), "--api-key", "test-key", "--output-md", str(report)]
    if with_json:
        args.extend(["--output-json", str(output)])
    assert scorer.main(args) == 0
    markdown = report.read_text(encoding="utf-8")
    assert "有效理由 🌱" in markdown
    assert "无效字符 \\ud800" in markdown and "需人工复核" in markdown
    assert capsys.readouterr().out == markdown
    if with_json:
        rows = {row["number"]: row for row in json.loads(output.read_text(encoding="utf-8"))}
        assert rows[42]["llm"] == valid
        assert rows[43]["llm"] == invalid
        assert rows[43]["scoring"]["evaluation_failed"]
        assert rows[43]["scoring"]["suggested_labels"] == []


@pytest.mark.parametrize(("literal", "stored"), [("1e400", "inf"), ("-1e400", "-inf"), ("NaN", "nan"), ("Infinity", "inf"), ("-Infinity", "-inf")])
def test_mixed_report_serializes_nonfinite_model_values_as_text(scorer, monkeypatch, tmp_path, issue, facts, literal, stored):
    source, output, report = [tmp_path / name for name in ("issues.json", "results.json", "report.md")]
    other = {**issue, "number": 43, "title": "另一个问题", "url": issue["url"].removesuffix("42") + "43"}
    source.write_text(json.dumps([issue, other]), encoding="utf-8")
    valid = response(facts)
    invalid = response({**facts, "reason_zh": "numeric reason"})
    part = invalid["output"][0]["content"][0]
    part["text"] = part["text"].replace('"numeric reason"', literal)
    invalid["usage"]["details"] = {"tokens": [float("inf")]}

    def urlopen(request, **kwargs):
        title = json.loads(json.loads(request.data)["input"][1]["content"])["title"]
        return io.BytesIO(json.dumps(invalid if title == other["title"] else valid).encode("utf-8"))

    def reject_constant(value):
        raise ValueError(f"Non-JSON constant: {value}")

    monkeypatch.setattr(scorer.urllib.request, "urlopen", urlopen)
    assert scorer.main(["--input-json", str(source), "--api-key", "test-key", "--output-json", str(output), "--output-md", str(report)]) == 0
    rows = {row["number"]: row for row in json.loads(output.read_text(encoding="utf-8"), parse_constant=reject_constant)}
    assert rows[42]["llm"] == facts
    assert rows[42]["usage"] == valid["usage"]
    assert not rows[42]["scoring"]["needs_review"]
    assert rows[43]["llm"] == {**facts, "reason_zh": stored}
    assert rows[43]["usage"]["details"] == {"tokens": ["inf"]}
    assert rows[43]["scoring"]["needs_review"]
    assert rows[43]["scoring"]["evaluation_failed"]
    assert rows[43]["scoring"]["suggested_labels"] == []
    markdown = report.read_text(encoding="utf-8")
    assert facts["reason_zh"] in markdown
    invalid_row = next(line for line in markdown.splitlines() if "[#43]" in line)
    assert f"| {stored} |" in invalid_row and "需人工复核" in invalid_row


@pytest.mark.parametrize("all_fail", [True, False])
def test_report_exit_status_distinguishes_total_provider_failure(scorer, monkeypatch, tmp_path, issue, facts, capsys, all_fail):
    source, output, report = [tmp_path / name for name in ("issues.json", "results.json", "report.md")]
    other = {**issue, "number": 43, "title": "另一条 Issue"}
    source.write_text(json.dumps([issue, other]), encoding="utf-8")
    calls = []

    def urlopen(request, **kwargs):
        title = json.loads(json.loads(request.data)["input"][1]["content"])["title"]
        calls.append(title)
        if all_fail or title == other["title"]:
            raise urllib.error.HTTPError(request.full_url, 401, "private-provider-error", {}, None)
        return io.BytesIO(json.dumps(response(facts)).encode())

    monkeypatch.setattr(scorer.urllib.request, "urlopen", urlopen)
    status = scorer.main(["--input-json", str(source), "--output-json", str(output), "--output-md", str(report), "--api-key", "test-key", "--workers", "1"])
    assert status == (1 if all_fail else 0)
    assert calls == [issue["title"], other["title"]]
    rows = {row["number"]: row["scoring"] for row in json.loads(output.read_text(encoding="utf-8"))}
    assert rows[42]["needs_review"] is all_fail
    assert rows[43]["needs_review"]
    assert rows[43]["suggested_labels"] == []
    assert "HTTP 401" in report.read_text(encoding="utf-8")
    error = capsys.readouterr().err
    if all_fail:
        assert "#42" in error and "#43" in error
    assert "private-provider-error" not in error


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        (None, "JSON object"),
        ({"number": "43"}, "positive integer"),
        ({"number": True}, "positive integer"),
        ({"number": 0}, "positive integer"),
        ({"title": 123}, "title"),
        ({"body": {}}, "body"),
        ({"url": []}, "url"),
        ({"labels": [None]}, "labels"),
        ({"labels": [{}]}, "labels"),
    ],
)
@pytest.mark.parametrize("select_issue", [False, True], ids=["report", "single-issue-dry-run"])
def test_export_rejects_invalid_records_before_model_calls(scorer, monkeypatch, tmp_path, issue, capsys, changes, error, select_issue):
    source, output, report = [tmp_path / name for name in ("issues.json", "results.json", "report.md")]
    second = None if changes is None else {**issue, "number": 43, **changes}
    source.write_text(json.dumps([issue, second]), encoding="utf-8")
    calls = []

    def urlopen(*args, **kwargs):
        calls.append(args)
        raise AssertionError("must validate the batch first")

    monkeypatch.setattr(scorer.urllib.request, "urlopen", urlopen)
    args = ["--input-json", str(source), "--output-json", str(output), "--output-md", str(report), "--api-key", "test-key"]
    if select_issue:
        args += ["--issue", "42", "--repo", "bytedance/deer-flow", "--dry-run"]
    assert scorer.main(args) == 1
    assert "record 2" in (stderr := capsys.readouterr().err)
    assert error in stderr
    assert calls == []
    assert not output.exists() and not report.exists()


@pytest.mark.parametrize("failure_first", [True, False])
@pytest.mark.parametrize("error_type", [http.client.IncompleteRead, ConnectionResetError])
def test_batch_retains_successes_and_failed_issue_on_unexpected_read_error(scorer, monkeypatch, tmp_path, issue, facts, capsys, failure_first, error_type):
    failed = {**issue, "number": 43, "url": "https://github.com/bytedance/deer-flow/issues/43", "title": "读取中断"}
    items = [failed, issue] if failure_first else [issue, failed]
    source = tmp_path / "issues.json"
    output = tmp_path / "results.json"
    report = tmp_path / "report.md"
    source.write_text(json.dumps(items), encoding="utf-8")
    calls = []

    class BrokenResponse(io.BytesIO):
        def read(self, *args, **kwargs):
            raise error_type(b"secret-from-response")

    def urlopen(request, **kwargs):
        title = json.loads(json.loads(request.data)["input"][1]["content"])["title"]
        calls.append(title)
        return BrokenResponse() if title == failed["title"] else io.BytesIO(json.dumps(response(facts)).encode())

    monkeypatch.setattr(scorer.urllib.request, "urlopen", urlopen)
    status = scorer.main(["--input-json", str(source), "--output-json", str(output), "--output-md", str(report), "--api-key", "test-key", "--repo", "bytedance/deer-flow", "--dry-run", "--workers", "1"])
    assert status == 1
    assert calls == [item["title"] for item in items]
    assert output.is_file() and report.is_file()
    results = {item["number"]: item for item in json.loads(output.read_text(encoding="utf-8"))}
    assert results[42]["llm"] == facts
    assert not results[42]["scoring"]["needs_review"]
    assert results[43]["scoring"]["needs_review"]
    assert results[43]["scoring"]["priority"] == "Needs-Info"
    assert results[43]["scoring"]["suggested_labels"] == []
    text = report.read_text(encoding="utf-8")
    assert "读取中断" in text and "工具调用失败" in text
    assert error_type.__name__ in text
    captured = capsys.readouterr()
    assert "#43" in captured.err
    commands = [line for line in captured.out.splitlines() if line.startswith("[dry-run]")]
    assert len(commands) == 1 and "/issues/42 " in commands[0]
    assert "secret-from-response" not in text + captured.out + captured.err


@pytest.mark.parametrize("issue_number", [None, 42])
def test_live_fetch_uses_supported_fields(scorer, monkeypatch, issue_number):
    record = {"number": 42, "url": "https://github.com/bytedance/deer-flow/issues/42"}
    calls = []

    def fake_gh(cmd, **kwargs):
        calls.append(cmd)
        fields = cmd[cmd.index("--json") + 1].split(",")
        if "authorAssociation" in fields:
            return subprocess.CompletedProcess(cmd, 1, "", "Unknown JSON field: authorAssociation")
        result = record if issue_number else [record]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(result), "")

    monkeypatch.setattr(scorer.subprocess, "run", fake_gh)
    assert scorer.fetch_issues_via_gh("bytedance/deer-flow", issue_number, 20, "bug") == [record]
    assert len(calls) == 1
    assert calls[0][:3] == ["gh", "issue", "view" if issue_number else "list"]
    assert calls[0][-2:] == (["--repo", "bytedance/deer-flow"] if issue_number else ["--label", "bug"])


@pytest.mark.parametrize(
    ("repo", "url", "error"),
    [
        (None, "https://github.com/bytedance/deer-flow/issues/42", "--repo is required"),
        ("bytedance/deer-flow", "https://github.com/example-fork/deer-flow/issues/42", "does not match --repo"),
        ("bytedance/deer-flow", "https://github.com/bytedance/deer-flow/issues/43", "must have a matching HTTPS issue URL"),
        ("bytedance/deer-flow", "https://example.com/bytedance/deer-flow/issues/42", "does not match --repo"),
        ("bytedance/deer-flow", "", "must have a matching HTTPS issue URL"),
        ("bytedance/deer-flow", "https://github.com/bytedance/deer-flow/issues/42#issuecomment-123", "must have a matching HTTPS issue URL"),
        ("bytedance/deer-flow", "https://github.com/bytedance/deer-flow/issues/42?foo=1", "must have a matching HTTPS issue URL"),
    ],
)
@pytest.mark.parametrize("label_mode", ["--dry-run", "--apply-labels"])
def test_label_modes_reject_entire_invalid_export_before_any_calls(scorer, transport, monkeypatch, tmp_path, capsys, repo, url, error, label_mode):
    monkeypatch.delenv("GH_HOST", raising=False)
    input_file = tmp_path / "issues.json"
    input_file.write_text(
        json.dumps(
            [
                {"number": 41, "url": "https://github.com/bytedance/deer-flow/issues/41", "title": "[bug] Startup failure"},
                {"number": 42, "url": url, "title": "[bug] Startup failure"},
            ]
        ),
        encoding="utf-8",
    )
    gh_calls = []
    model_calls = transport({})

    def fake_gh(cmd, **kwargs):
        gh_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(scorer.subprocess, "run", fake_gh)
    args = ["--input-json", str(input_file), "--api-key", "test-key", label_mode]
    if repo:
        args += ["--repo", repo]
    assert scorer.main(args) == 1
    assert error in capsys.readouterr().err
    assert model_calls == []
    assert gh_calls == []
