"""Resolve direct user model choices without calling a classifier or modifying state.

Only the caller's visible catalog supplies candidates. This deliberately handles
direct controls, not model mentions in documents, quotations or conditional text.
"""

from __future__ import annotations

import re
from typing import Any, Literal

ModelScope = Literal["task", "turn", "conversation"]

# A version next to one of these heads names an API, SDK or service, not a
# chat model: "v2 of the API", "v3 SDK for this turn", "API v12 to fetch the
# data", "这次用 v2 接口".
_NON_MODEL_VERSION = re.compile(
    # Latin nouns end on a word boundary so "Serverless" (a product tier) is not
    # read as "server"; the Chinese forms have no such boundary.
    r"\bv\d+(?:\.\d+)*(?:\s+of)?\s+(?:the\s+)?(?:apis?|sdks?|endpoints?|servers?|services?|interfaces?|clients?|versions?)\b"
    r"|\b(?:apis?|sdks?|endpoints?|servers?|services?|interfaces?|clients?)\s+v\d+(?:\.\d+)*"
    # "服务版" is a product tier, not a service reference, so the compact Chinese
    # branch stops before that suffix.
    r"|\bv\d+(?:\.\d+)*(?:\s+of)?\s*(?:接口|服务)(?!版)",
    re.IGNORECASE,
)

# Analytical and statistical methods read as task wording even when a definite
# article and a two-word capitalised name make them look like a product tier:
# "the Monte Carlo model", "the Gaussian mixture model". Without this the
# definite form interrupts the task, and once a model is picked the method
# wording is dropped from the submitted text.
#
# These only apply to the noun phrase that names the model, never to a
# qualifier after it: "the Claude Sonnet model from our Monte Carlo benchmark"
# still asks for Claude Sonnet.
_METHOD_TERMS_LATIN = re.compile(
    r"\b(?:monte\s+carlo|bayesian|arima|sarima|markov|kalman|gaussian|newtonian|"
    r"eulerian|fourier|lagrangian|regression|random\s+forest|gradient\s+boosting|"
    r"neural\s+network|hidden\s+markov|finite\s+element|mixed\s+effects|"
    r"linear\s+programming|simulation)\b",
    re.IGNORECASE,
)
# The Chinese capture already stops at the noun, so these stay whole-query.
_METHOD_TERMS_CJK = re.compile(r"贝叶斯|马尔可夫|卡尔曼|高斯|蒙特卡洛|蒙特卡罗|回归模型|傅里叶")

_PATTERNS = (
    ("conversation", r"^(?:请)?(?:以后|今后|接下来)(?:这个对话|这段对话|这里)?(?:都|一直|默认)?(?:用|使用|改用|换成)\s*(.+?)(?:模型)?(?:[，。：:]|$)"),
    ("conversation", r"^(?:please\s+)?from now on\s+use\s+(.+?)(?:[,:]|$)"),
    ("task", r"^(?:请|麻烦)?你?(?:找|让|叫)\s*(.+?)\s*(?:去|来)?(?:处理|做|解决|分析|计算|回答|帮我)"),
    ("task", r"^(?:这个|这部分|这件事|这个任务).{0,16}?(?:交给|让)\s*(.+?)\s*(?:去|来)?(?:处理|做|解决|分析|计算|回答)"),
    ("task", r"^(?:please\s+)?(?:ask|delegate to)\s+(.+?)\s+to\s+"),
    ("turn", r"^(?:请)?(?:这次|本次|这一轮)(?:请)?(?:用|使用|改用|换成)\s*(.+?)(?:\s*(?:模型)?(?P<action>帮我|来|去|处理|计算|回答|分析|生成|写|做|[，：:])|$)"),
    ("turn", r"^(?:please\s+)?use\s+(.+?)\s+for this\s+(?:turn|task)\b"),
    (None, r"^(?:请)?(?:用|使用|改用|换成)\s*(.+?)(?:\s*(?:模型)?(?P<action>帮我|来|去|处理|计算|回答|分析|生成|写|做|[，：:])|$)"),
    (None, r"^(?:please\s+)?use\s+(.+?)\s+to\s+"),
)


def _tokens(value: str) -> list[str]:
    # Keep decimal versions intact: 4.1 must not accidentally match 4.10.
    return [part for part in re.findall(r"[a-z]+|\d+(?:\.\d+)*|[\u4e00-\u9fff]+", value.casefold()) if part != "v"]


def _spellings(model: Any) -> list[str]:
    return [value for value in (model.name, model.display_name, model.model, *getattr(model, "aliases", ())) if isinstance(value, str) and value.strip()]


def _matches(query: str, model: Any) -> bool:
    wanted = _tokens(query)
    if not wanted:
        return False
    for spelling in _spellings(model):
        available = _tokens(spelling)
        # CamelCase names such as DeepSeek also admit their initials (ds).
        for word in re.findall(r"[A-Za-z]+", spelling):
            capitals = "".join(re.findall(r"[A-Z]", word))
            if len(capitals) > 1:
                available.append(capitals.casefold())
        if all(any(token == part if token[0].isdigit() else part.startswith(token) for part in available) for token in wanted):
            return True
    return False


# A noun phrase ends at a preposition, conjunction or determiner: what follows
# is a qualifier ("the Claude Sonnet model from our Monte Carlo benchmark"),
# while everything up to that word belongs to the name ("the Monte Carlo
# stochastic volatility model").
_PHRASE_STOP = frozenset(
    {
        "of",
        "in",
        "on",
        "at",
        "for",
        "to",
        "with",
        "from",
        "by",
        "after",
        "before",
        "during",
        "about",
        "alongside",
        "against",
        "via",
        "using",
        "through",
        "over",
        "under",
        "between",
        "into",
        "onto",
        "upon",
        "within",
        "without",
        "and",
        "or",
        "but",
        "then",
        "so",
        "that",
        "which",
        "as",
        "than",
        "when",
        "while",
        "if",
        "per",
        "based",
        "according",
        "the",
        "a",
        "an",
        "our",
        "their",
        "your",
        "its",
        "this",
        "these",
        "those",
        "my",
        "his",
        "her",
        "some",
        "any",
        "every",
        "each",
        "another",
    }
)


def _model_phrase(query: str) -> str:
    """The noun phrase that names the model, not the qualifiers around it.

    "the Monte Carlo stochastic volatility model" names a method and has to read
    as task text, while "the Claude Sonnet model from our Monte Carlo benchmark"
    names a product whose qualifier must not decide the outcome.
    """
    match = re.search(r"\bmodels?\b|模型", query, re.IGNORECASE)
    if match is None:
        return query
    head = query[: match.end()]
    if match.group(0) == "模型":
        # Chinese has no word boundaries, so the qualifier is bounded by the
        # last separator before the noun instead of by tokens.
        return re.split(r"[，。：:；;,、]", head)[-1][-12:]
    kept: list[str] = []
    for word in reversed(head.split()):
        bare = word.strip("，,。.：:;；()（）").casefold()
        if kept and bare in _PHRASE_STOP:
            break
        kept.append(word)
    return " ".join(reversed(kept))


def _names_a_model(query: str, scope: ModelScope | None) -> bool:
    """A model noun names a choice only when the request says so.

    A name carrying a version ("GPT-4", "Qwen3") is a product wherever it
    appears, and so is a two-word capitalised name ("Claude Sonnet",
    "Gemini Flash"). Statistical wording is not: the broad "use … to …" grammar
    reads "a Bayesian model", "an ARIMA model" and "a Monte Carlo model" as
    task text, and the indefinite article marks them as common nouns. A
    definite method phrase is task text too ("the Monte Carlo model"), which no
    article or grammar reveals, so those terms are listed — but only as far as
    the noun that names the model, since a method word can sit in a qualifier
    after a real name ("the Claude Sonnet model from our Monte Carlo
    benchmark"). A single capitalised word stays text unless the request is
    scoped to this turn or the conversation ("for this turn", "这次用", "以后");
    no grammar separates "the Bayesian model" from "the Claude model", so the
    scoped form is where a bare name counts.
    """
    if not re.search(r"\bmodels?\b|模型", query, re.IGNORECASE):
        return False
    phrase = _model_phrase(query)
    if _METHOD_TERMS_LATIN.search(phrase) or _METHOD_TERMS_CJK.search(phrase):
        return False
    if re.search(r"[A-Za-z][A-Za-z0-9._\-]*\d", query):
        return True
    # A two-word family and tier directly before the noun ("the Claude Sonnet
    # model"). An indefinite article marks a common noun instead ("a Monte
    # Carlo model").
    if not re.match(r"(?:a|an)\s", query) and re.search(r"\b[A-Z][a-z][A-Za-z0-9._\-]*\s+[A-Z][a-z][A-Za-z0-9._\-]*\s+models?\b", query):
        return True
    if scope not in {"turn", "conversation"}:
        return False
    return re.search(r"[A-Z][A-Za-z0-9._\-]*|[A-Za-z][A-Za-z0-9._\-]*\s*模型", query) is not None


def resolve_model_control(text: str, models: list[Any], *, model_name: str | None = None, scope: ModelScope | None = None) -> dict[str, Any]:
    """Return a read-only decision; explicit selections are checked afresh.

    The host must enforce model:use before execution. Visibility is not permission
    to use a model. Text must be the user's direct input, never attachment text.
    """
    result: dict[str, Any] = {"status": "none", "scope": None, "query": "", "model_name": None, "candidates": [], "task_offset": 0}
    if len(text) > 4000 or "\n" in text.split("：", 1)[0].split(":", 1)[0] or text.lstrip().startswith(("`", '"', "“", "'")):
        return result
    for found_scope, pattern in _PATTERNS:
        match = re.match(pattern, text.strip(), re.IGNORECASE)
        if match:
            query = match.group(1).strip()
            break
    else:
        return result
    if model_name is not None:
        candidates = [model for model in models if model.name == model_name]
        if not candidates:
            candidates = [model for model in models if _matches(model_name, model)]
    else:
        candidates = [model for model in models if _matches(query, model)]
    # A versioned name ("opus v4") is a model choice the user expects, so it
    # must not run on the default. The noun by itself is task wording ("use a
    # regression model to analyze"), and a version on an API or SDK is a tool
    # reference; blocking either would drop the user's task wording.
    chosen_scope = scope or found_scope
    versioned = re.search(r"\bv\d", query, re.IGNORECASE) is not None and _NON_MODEL_VERSION.search(query) is None
    if not candidates and model_name is None and not versioned and not _names_a_model(query, chosen_scope):
        return result
    offset = len(text) - len(text.lstrip()) + match.end()
    if match.groupdict().get("action") in {"处理", "计算", "回答", "分析", "生成", "写", "做"}:
        offset = len(text) - len(text.lstrip()) + match.start("action")
    while offset < len(text) and (text[offset].isspace() or text[offset] in "，。：:,"):
        offset += 1
    result.update(scope=chosen_scope, query=query, candidates=[{"name": m.name, "label": m.display_name or m.name} for m in candidates], task_offset=offset)
    if not candidates:
        result["status"] = "unavailable"
    elif len(candidates) != 1 or result["scope"] is None:
        result["status"] = "ambiguous"
    else:
        result.update(status="resolved", model_name=candidates[0].name)
    return result


def authorize_selected_model(model_name: str, *, context: Any, app_config: Any) -> None:
    """Check an explicit choice without the lead agent's default substitution.

    Run off-loop: provider resolution and authorization can perform blocking I/O.
    Explicit denials reject; provider failures retain the deployment's policy.
    """
    if app_config.get_model_config(model_name) is None:
        raise ValueError("The selected model is not configured.")
    authz = getattr(app_config, "authorization", None)
    if authz is None or authz.enabled is not True:
        return
    from deerflow.authz.principal import build_principal_from_context
    from deerflow.authz.provider import AuthzDecision, AuthzRequest
    from deerflow.authz.runtime import resolve_authorization_provider

    try:
        provider = resolve_authorization_provider(authz)
        if provider is None:
            raise RuntimeError("Authorization provider unavailable")
        principal = build_principal_from_context(context, default_role=authz.default_role)
        decision = provider.authorize(AuthzRequest(principal=principal, resource="model", action="use", target=model_name))
        if not isinstance(decision, AuthzDecision):
            raise TypeError("Invalid authorization result")
    except Exception:
        if authz.fail_closed:
            raise ValueError("Model authorization is unavailable.") from None
        return
    if not decision.allow:
        raise ValueError("The selected model is not available for your role.")


def bind_selected_task_model(tools: list[Any], model_name: str) -> list[Any]:
    """Expose this run's resolved choice in the task parameter, not a prompt.

    Clone both schema and tool: parallel runs must never rewrite the singleton.
    No unfiltered model catalog or provider configuration is exposed.
    """
    from pydantic import Field, create_model

    selected = []
    for tool in tools:
        schema = getattr(tool, "args_schema", None)
        if tool.name != "task" or not isinstance(schema, type) or "model_name" not in schema.model_fields:
            selected.append(tool)
            continue
        selected_schema = create_model(
            "SelectedTaskModel",
            __base__=schema,
            model_name=(Literal[model_name] | None, Field(default=model_name, description="The user's selected model for this child task; the parent model is unchanged.")),
        )
        selected.append(tool.model_copy(update={"args_schema": selected_schema}))
    return selected
