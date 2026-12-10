"""The owner's HTTP surface and the install contract, through FastAPI's TestClient."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from deerflow_extension_api import ExtensionPrincipal, Placement
from deerflow_extension_api.auth import EXTENSION_PRINCIPAL_RESOLVER_KEY
from fakes import BASE_MAIN, FIXED_MAIN, OWNER, SKILL, FakeEvidence, FakeModel, FakeMutations, deps, revise
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deerflow_extension_skill_review import install, settings_from_config
from deerflow_extension_skill_review.service import ReviewJob, ReviewService, ReviewSettings, build_router
from deerflow_extension_skill_review.trigger import ReviewMiddlewareContributor, ReviewTaskLifecycle


def _client(mutations: FakeMutations) -> tuple[TestClient, dict[str, str]]:
    """A Gateway stand-in: the lifespan starts the service and seeds one candidate."""
    service = ReviewService(ReviewSettings(threshold=1, seal_retry_delays=()))
    seeded: dict[str, str] = {}

    @asynccontextmanager
    async def lifespan(app):
        await service.start(deps(FakeEvidence(), FakeModel(revise()), mutations))
        result = await service.review(ReviewJob(thread_id="thread-1", run_id="run-1", rounds=12))
        seeded["candidate_id"] = result.candidate_id
        yield
        await service.stop()

    app = FastAPI(lifespan=lifespan)
    app.include_router(build_router(service))
    return TestClient(app), seeded


def _as(client: TestClient, user_id: str | None) -> None:
    def resolver(request):
        return ExtensionPrincipal(user_id=user_id) if user_id else None

    setattr(client.app.state, EXTENSION_PRINCIPAL_RESOLVER_KEY, resolver)


def test_the_owner_reviews_the_diff_applies_and_reverts():
    mutations = FakeMutations()
    client, seeded = _client(mutations)
    with client:
        _as(client, OWNER)
        base = "/api/extension-skill-review"
        assert client.get(f"{base}/health").json()["ready"] is True

        (listed,) = client.get(f"{base}/candidates").json()["candidates"]
        assert listed["candidate_id"] == seeded["candidate_id"]
        assert (listed["skill_name"], listed["state"], listed["evidence_seqs"]) == (SKILL, "pending", [5, 7])

        detail = client.get(f"{base}/candidates/{listed['candidate_id']}").json()
        assert "+Run `python scripts/report.py --format csv`." in detail["diff"]

        applied = client.post(f"{base}/candidates/{listed['candidate_id']}/apply", json={})
        assert applied.status_code == 200 and applied.json()["publication"] == "APPLIED"
        assert mutations.main[SKILL] == FIXED_MAIN
        retry = client.post(f"{base}/candidates/{listed['candidate_id']}/apply", json={})
        assert retry.status_code == 200 and retry.json() == applied.json(), "a retry returns the original commit"
        assert mutations.commit_calls == 1

        reverted = client.post(f"{base}/candidates/{listed['candidate_id']}/revert", json={})
        assert reverted.status_code == 200 and reverted.json()["reverts"] == applied.json()["operation_id"]
        assert mutations.main[SKILL] == BASE_MAIN


def test_discard_through_the_route():
    mutations = FakeMutations()
    client, seeded = _client(mutations)
    with client:
        _as(client, OWNER)
        response = client.post(f"/api/extension-skill-review/candidates/{seeded['candidate_id']}/discard")
        assert response.json() == {"candidate_id": seeded["candidate_id"], "state": "discarded"}
        assert mutations.proposals[seeded["candidate_id"]].state == "DISCARDED"


def test_routes_bind_the_caller():
    mutations = FakeMutations()
    client, seeded = _client(mutations)
    base = "/api/extension-skill-review"
    candidate = seeded
    with client:
        _as(client, None)
        assert client.get(f"{base}/candidates").status_code == 401
        assert client.post(f"{base}/candidates/{candidate['candidate_id']}/apply", json={}).status_code == 401

        _as(client, "someone-else")
        assert client.get(f"{base}/candidates").json() == {"candidates": []}
        assert client.get(f"{base}/candidates/{candidate['candidate_id']}").status_code == 404
        for action in ("apply", "discard", "revert"):
            assert client.post(f"{base}/candidates/{candidate['candidate_id']}/{action}", json={}).status_code == 404
    assert mutations.main[SKILL] == BASE_MAIN


class _Registry:
    def __init__(self) -> None:
        self.middleware, self.lifecycle, self.services, self.router_sets = [], [], [], []

    def middlewares(self, contributor):
        self.middleware.append(contributor)

    def task_lifecycle(self, contributor):
        self.lifecycle.append(contributor)

    def service(self, service):
        self.services.append(service)

    def routers(self, routers):
        self.router_sets.append(tuple(routers))


def test_install_registers_the_counter_trigger_service_and_routes():
    registry = _Registry()
    install(registry, {"threshold": 4, "model_role": "fast"})
    (contributor,), (lifecycle,), (service,), ((router,),) = registry.middleware, registry.lifecycle, registry.services, registry.router_sets
    assert isinstance(contributor, ReviewMiddlewareContributor)
    assert isinstance(lifecycle, ReviewTaskLifecycle)
    assert (service.settings.threshold, service.settings.model_role) == (4, "fast")
    assert router.prefix == "/api/extension-skill-review"
    assert Placement.MODEL_LOGICAL.value == "model_logical"


def test_install_can_be_switched_off():
    registry = _Registry()
    install(registry, {"enabled": False})
    assert registry.services == [] and registry.middleware == []


@pytest.mark.parametrize(
    "config",
    [
        {"enabled": "false"},
        {"threshold": 0},
        {"threshold": True},
        {"cooldown_runs": -1},
        {"model_role": ""},
        {"timeout_seconds": 0},
        {"max_events": 5000},
        {"treshold": 5},
    ],
)
def test_a_mistyped_config_fails_the_install(config):
    with pytest.raises(ValueError, match="skill-review"):
        install(_Registry(), config)


def test_defaults():
    settings = settings_from_config({})
    assert (settings.threshold, settings.cooldown_runs, settings.max_queue, settings.model_role) == (10, 3, 8, None)
