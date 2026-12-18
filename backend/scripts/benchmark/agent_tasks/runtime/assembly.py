"""Capture and fingerprint agent descriptors in the Gateway that built them."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..core.bundle import (
    TrialError,
    TrialStatus,
    read_json,
    write_json,
)
from ..core.config import PINS, docker_pins, env_references, isolated_env, observer_environment, prepare_home, redact, redact_text, redaction_values
from ..core.environment import FrozenEnvironment
from ..core.evidence import EvidencePlan
from ..core.materials import PreparedArm
from ..core.materials.harness import Identity, Receipt, validate_receipt
from ..core.spec import MAX_STEPS
from . import collector, worker
from .gateway import Gateway, wait_terminal
from .worker import HOME_DIR, INPUT_FILE

# Carries ``plan``'s salt for the resolved-descriptor digest to an assembly process.
COMPARE_SALT_ENV = "AGENT_TASKS_COMPARE_SALT"
ASSEMBLY_FILE = "assembly.json"

LEAD_TEMPLATE = "deerflow-lead-agent-v1"


class MountedObservers(collector.ObservationCollector):
    """Count event observers per served app and middleware per lead stack."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bindings = json.loads(os.environ["AGENT_TASKS_OBSERVER_BINDINGS"])
        self.events = {item["name"]: item for item in self.plan.observers if item.get("registration") == "context_compaction_observer"}
        self.extensions = None
        self.pending = {}

    @staticmethod
    def _check_implementation(use, identity):
        module = sys.modules.get(use.split(":")[0])
        filename = getattr(module, "__file__", None)
        if not filename or Path(filename).is_symlink() or hashlib.sha256(Path(filename).read_bytes()).hexdigest() != identity["digest"]:
            raise collector.ObserverPreflightError("wrong observer implementation")

    def check_app(self, extensions):
        # Importing the Gateway constructs a separate, unserved app. Only
        # inspect the immutable snapshot of the app inside this TestClient.
        if self.extensions is not None or list(self.bindings) != [item["name"] for item in self.plan.observers]:
            raise collector.ObserverPreflightError("unexpected app or observer binding order")
        self.extensions = extensions
        registered = extensions.context_compaction_observers
        sources = [source for source, _ in registered]
        if sources != [self.bindings[name][0] for name in self.events]:
            raise collector.ObserverPreflightError("missing, extra or duplicate compaction observer")
        if any(source in sources for source, _ in extensions.middleware_contributors):
            raise collector.ObserverPreflightError("event observer contributed middleware")
        for (source, observer), identity in zip(registered, self.events.values(), strict=True):
            self._check_implementation(source, identity)
            callback = getattr(observer, "on_context_compacted", None)
            if not inspect.iscoroutinefunction(callback) or callback.__module__ != source.partition(":")[0] or getattr(observer, "identity", None) != identity:
                raise collector.ObserverPreflightError("wrong compaction observer implementation or identity")
            super().register(identity, mounts=sources.count(source))

    def register(self, identity, *, mounts=1):
        name = identity.get("name")
        if self.pending.get(name, identity) != identity or mounts != 1:
            raise collector.ObserverPreflightError("inconsistent observer registration")
        self.pending[name] = dict(identity)

    def confirm(self, descriptor, extensions):
        if extensions is not self.extensions:
            raise collector.ObserverPreflightError("the lead did not use the served app's extensions")
        if self.bindings.keys() - self.events.keys() != self.pending.keys():
            raise collector.ObserverPreflightError("missing or extra observer registration")
        for name, (use, expected) in self.bindings.items():
            actual = [m.name for m in descriptor.middlewares if m.extension == use]
            if name in self.events:
                if actual or expected:
                    raise collector.ObserverPreflightError("event observer mounted as middleware")
                continue
            self._check_implementation(use, self.pending[name])
            if not actual or len(set(actual)) != len(actual) or (expected and sorted(actual) != sorted(expected)):
                raise collector.ObserverPreflightError("missing or duplicate middleware on lead stack")
            super().register(self.pending[name])
        self.pending.clear()
        self.require_planned_observers()


def check_app_observers(app: Any) -> None:
    collecting = collector.active()
    if isinstance(collecting, MountedObservers):
        collecting.check_app(app.state.extensions)


class Captured:
    """The descriptors built in this process, lead agent and subagents apart."""

    def __init__(self) -> None:
        self.lead: list[Any] = []
        self.subagents: list[Any] = []


def _is_lead(descriptor: Any) -> bool:
    policies = getattr(descriptor, "effective_policies", None) or {}
    return policies.get("prompt_template_id", LEAD_TEMPLATE) == LEAD_TEMPLATE


def capture_descriptors(*, stop: bool = False) -> Captured:
    """Record every descriptor built in this process.

    The run metadata carries only a keyed digest of the descriptor, and the key
    is random per process, so the process reads the descriptor where it is
    built. The subagent executor builds descriptors with the same function and
    its own prompt template; those are kept apart, because the arm is the lead
    agent. A trial only observes: the result is returned unchanged. With
    ``stop`` the lead assembly raises after the descriptor is recorded.
    """
    from deerflow.agents import assembly_descriptor

    captured = Captured()
    build = assembly_descriptor.build_assembly_descriptor

    def recording_build(*args: Any, **kwargs: Any) -> Any:
        descriptor = build(*args, **kwargs)
        if not _is_lead(descriptor):
            captured.subagents.append(descriptor)
            return descriptor
        collecting = collector.active()
        if isinstance(collecting, MountedObservers):
            from deerflow.extensions import get_agent_build_extensions

            collecting.confirm(descriptor, get_agent_build_extensions())
        captured.lead.append(descriptor)
        if stop:
            raise AssemblyCaptured("plan stops the run at the end of assembly")
        return descriptor

    assembly_descriptor.build_assembly_descriptor = recording_build
    return captured


def assembly_verdict(status: TrialStatus, error: TrialError | None, planned: str | None, lead_fingerprints: list[str], ran: bool) -> tuple[TrialStatus, TrialError | None]:
    """Turn a trial whose lead agent is not the planned one into a harness error.

    This overrides a timeout too: a budget stop of the wrong agent says nothing
    about the arm either.
    """
    if planned is None or not ran or status == "harness_error" or lead_fingerprints == [planned]:
        return status, error
    return "harness_error", TrialError(phase="run", type="AssemblyMismatch", message=f"plan assembled {planned[:12]} for this arm, the Gateway assembled {[item[:12] for item in lead_fingerprints]}; see {ASSEMBLY_FILE}")


def descriptor_dict(descriptor: Any) -> dict[str, Any]:
    import dataclasses

    return json.loads(json.dumps(dataclasses.asdict(descriptor), default=str))


def assembly_fingerprint(descriptor: dict[str, Any]) -> str:
    """The fingerprint of a redacted descriptor, the same function in ``plan`` and in a trial.

    It is ``AgentAssemblyDescriptor.fingerprint`` of the descriptor rebuilt
    from ``descriptor`` (``descriptor_dict`` after ``config.redact``), so it
    covers the same fields as the Gateway's own fingerprint and is never a
    hash of a credential.
    """
    from deerflow_extension_api.assembly import AgentAssemblyDescriptor, MiddlewareDescriptor, ToolDescriptor

    fields = dict(descriptor)
    fields["tools"] = tuple(ToolDescriptor(**tool) for tool in fields["tools"])
    fields["middlewares"] = tuple(MiddlewareDescriptor(**middleware) for middleware in fields["middlewares"])
    fields["deferred_tool_names"] = tuple(fields["deferred_tool_names"])
    fields["enabled_skills"] = tuple(fields["enabled_skills"])
    return AgentAssemblyDescriptor(**fields).fingerprint


# The pins whose effect a trial checks on the configuration the Gateway loaded:
# a pin that never reached the Gateway (an environment override, a renamed
# field) would otherwise pass unseen.
_LOADED_PINS: dict[str, Any] = {
    "memory.enabled": False,
    "memory.injection_enabled": False,
    "title.enabled": False,
    "run_events.backend": "db",
    "run_events.track_token_usage": True,
    "guardrails.enabled": False,
    "hitl_approval.enabled": False,
    "computer_use.enabled": False,
    "max_recursion_limit": MAX_STEPS,
    "log_level": "info",
}


def check_pins(environment: FrozenEnvironment | None = None, container_prefix: str | None = None) -> None:
    """Raise when the configuration the Gateway loaded differs from a pin in ``_LOADED_PINS``."""
    from deerflow.config.app_config import get_app_config
    from deerflow.config.sandbox_config import SandboxConfig

    config: Any = get_app_config()
    wrong = []
    for dotted, expected in _LOADED_PINS.items():
        value = config
        for key in dotted.split("."):
            value = getattr(value, key)
        if value != expected:
            wrong.append(f"{dotted}={value!r} (pinned {expected!r})")
    pins = docker_pins(environment, container_prefix) if environment and environment.provider == "aio-docker" else PINS
    if config.sandbox != SandboxConfig.model_validate(pins["sandbox"]):
        wrong.append("sandbox")
    if environment and environment.provider == "aio-docker":
        for name in ("tools", "tool_groups"):
            if [entry.model_dump(exclude_unset=True) for entry in getattr(config, name)] != pins[name]:
                wrong.append(name)
        if config.skills.container_path != pins["skills"]["container_path"]:
            wrong.append("skills.container_path")
    if wrong:
        raise RuntimeError(f"the Gateway did not load the runner's pins: {', '.join(wrong)}")


def write_assembly(directory: Path, lead: list[dict[str, Any]], subagents: list[dict[str, Any]], planned: str | None) -> None:
    """The lead-agent descriptors the Gateway built, checked against the plan, and any subagent descriptors. All redacted."""
    fingerprints = [assembly_fingerprint(descriptor) for descriptor in lead]
    write_json(
        directory / ASSEMBLY_FILE,
        {
            "planned_fingerprint": planned,
            "fingerprints": fingerprints,
            "matches_plan": bool(lead) and all(fingerprint == planned for fingerprint in fingerprints),
            "descriptors": lead,
            "subagent_fingerprints": [assembly_fingerprint(descriptor) for descriptor in subagents],
            "subagent_descriptors": subagents,
        },
    )


# --------------------------------------------------------------------------
# Assembly process (used by ``plan``)
# --------------------------------------------------------------------------


class AssemblyCaptured(Exception):
    """Ends a plan run at the end of agent assembly, before any model call."""


def assemble_main(directory: Path) -> int:
    """Assemble the lead agent through the run worker and stop before the model.

    A bare factory call misses what the worker installs into the run context
    (run input control, agent runs), so ``plan`` starts a real run with the
    trial's context, records the descriptor where the factory builds it, and
    raises there. The run ends in an error and the model is never called.
    """
    inputs = read_json(directory / INPUT_FILE)
    values = redaction_values(inputs.get("redact_names") or [])
    if "source" in inputs:
        worker.check_launch(Path(inputs["source"]))
    captured = capture_descriptors(stop=True)
    descriptors = captured.lead
    from starlette.testclient import TestClient

    from app.gateway.app import create_app

    with TestClient(create_app()) as client:
        check_app_observers(client.app)
        environment = FrozenEnvironment.model_validate(inputs["environment"]) if "environment" in inputs else None
        check_pins(environment, inputs.get("container_prefix"))
        gateway = Gateway(client)
        gateway.login()
        thread_id = gateway.create_thread()
        run_id = gateway.start_run(thread_id, inputs["text"], inputs["context"], inputs["recursion_limit"])
        record = wait_terminal(gateway, thread_id, run_id, time.monotonic() + inputs["timeout"])
    if record is None:
        raise RuntimeError("the plan run did not stop at assembly in time")
    if len(descriptors) != 1:
        raise RuntimeError(f"expected one lead-agent assembly, saw {len(descriptors)}; run status {record['status']}")
    if record.get("llm_call_count"):
        raise RuntimeError(f"the plan run reached the model ({record['llm_call_count']} calls)")
    raw = descriptor_dict(descriptors[0])
    if environment and environment.provider == "aio-docker" and not any(tool["name"] == "bash" for tool in raw["tools"]):
        raise RuntimeError("the Docker environment requires the bash tool on the lead agent")
    descriptor = redact(raw, values)
    # The resolved descriptor, salted with a value only the plan process holds, so ``plan`` can tell two names for one value from two values.
    salt = os.environ.get(COMPARE_SALT_ENV, "")
    resolved = hashlib.sha256(f"{salt}\0{assembly_fingerprint(raw)}".encode()).hexdigest() if salt else None
    result = {"fingerprint": assembly_fingerprint(descriptor), "descriptor": descriptor, "resolved": resolved}
    if "source" in inputs:
        result["subject"] = worker.subject_receipt(Path(inputs["source"]), Identity.model_validate(inputs["identity"]), directory).model_dump(mode="json")
    write_json(directory / ASSEMBLY_FILE, result)
    return 0


def assemble_in_subprocess(
    directory: Path,
    config: dict[str, Any],
    context: dict[str, Any],
    *,
    text: str,
    timeout: float = 300,
    redact_names: list[str] | None = None,
    recursion_limit: int = MAX_STEPS,
    salt: str | None = None,
    prepared: PreparedArm | None = None,
    evidence: EvidencePlan | None = None,
    environment: FrozenEnvironment | None = None,
    container_prefix: str | None = None,
) -> dict[str, Any]:
    """Assemble one arm in a fresh process whose home is ``directory/home``.

    The descriptor comes back redacted and fingerprinted by ``assembly_fingerprint``.
    With ``salt`` the result also holds ``resolved``: a digest of the
    unredacted descriptor salted with it. The salt goes to the process in its
    environment and is never written to a file.
    """
    directory = Path(directory).absolute()
    directory.mkdir(parents=True, exist_ok=True)
    paths = prepare_home(directory / HOME_DIR, config)
    source = prepared.install(directory / HOME_DIR) if prepared else None
    names = sorted(env_references(config) | set(redact_names or ()))
    env = isolated_env(paths, references=env_references(config), extra={COMPARE_SALT_ENV: salt} if salt else None)
    inputs = {"context": context, "text": text, "timeout": timeout, "redact_names": names, "recursion_limit": recursion_limit}
    if environment:
        from .environments import worker_env

        env.update(worker_env(environment, container_prefix))
        if environment.provider == "aio-docker":
            env["AGENT_TASKS_ENV_DIR"] = str(directory)
            env["AGENT_TASKS_PREVIEW"] = "1"
        inputs.update(environment=environment.model_dump(mode="json"), container_prefix=container_prefix)
    if source:
        worker.launch_subject(env, *source)
        inputs.update(source=str(source[0]), identity=source[1].model_dump(mode="json"))
    if evidence:
        observer_environment(env, evidence)
        inputs["evidence_plan"] = evidence.model_dump(mode="json")
    write_json(directory / INPUT_FILE, inputs)
    try:
        result = subprocess.run(
            worker.module_command("assemble", str(directory)),
            cwd=paths["home"],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout + 60,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"assembling the agent did not finish within {timeout + 60}s") from exc
    if result.returncode != 0 or not (directory / ASSEMBLY_FILE).is_file():
        tail = "\n".join((result.stdout + result.stderr).strip().splitlines()[-30:])
        raise RuntimeError(redact_text(f"assembling the agent failed with exit code {result.returncode}:\n{tail}", redaction_values(names)))
    data = read_json(directory / ASSEMBLY_FILE)
    if prepared:
        prepared.check_descriptor(data["descriptor"])
    if source:
        validate_receipt(Receipt.model_validate(data["subject"]), source[0].name, source[1])
    return data
