"""Session-authenticated, owner-scoped UI preferences."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.gateway.auth_disabled import AUTH_SOURCE_SESSION
from app.gateway.deps import get_current_user_from_request
from deerflow.config.channel_connections_config import NotificationLocale
from deerflow.persistence.engine import get_session_factory
from deerflow.persistence.user.preferences import UserPreferencesRepository

router = APIRouter(prefix="/api/v1/auth/preferences", tags=["auth"])


def _has_unpaired_surrogate(value: object) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return True
        elif isinstance(item, dict):
            for key, nested in item.items():
                stack.append(key)
                stack.append(nested)
        elif isinstance(item, list):
            stack.extend(item)
    return False


async def _reject_unpaired_surrogates(request: Request) -> None:
    # JSON can carry an escaped unpaired surrogate. Pydantic rejects it, but
    # FastAPI echoes rejected input in the 422 body, and rendering that body as
    # UTF-8 would fail with a 500. Reject the request before validation with a
    # safe detail that does not repeat the value.
    try:
        body = await request.json()
    except Exception:
        return
    if not _has_unpaired_surrogate(body):
        return
    loc = ["body"]
    if isinstance(body, dict) and _has_unpaired_surrogate(body.get("nav_layout")):
        loc = ["body", "nav_layout"]
    raise HTTPException(
        status_code=422,
        detail=[{"type": "value_error", "loc": loc, "msg": "request must contain only valid Unicode text"}],
    )


class NavLayout(BaseModel):
    # ``strict`` on the parent model does not reach nested models; repeat it
    # here so ``version: "1"`` or ``version: true`` cannot be coerced into 1.
    model_config = ConfigDict(extra="forbid", strict=True)
    # Accept any version >= 1 of this same shape so a newer client's layout
    # survives a rolling upgrade. A shape change needs a new preference key.
    version: Annotated[int, Field(ge=1)]
    # Only the structure is validated. Item keys are owned by the web app's
    # nav registry and outlive releases, so unknown keys must round-trip;
    # deduplication and ordering semantics stay in the frontend parser.
    primary: list[Annotated[str, StringConstraints(min_length=1, max_length=64)]] = Field(max_length=50)
    more: list[Annotated[str, StringConstraints(min_length=1, max_length=64)]] = Field(max_length=50)


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    notification_enabled: bool | None = None
    model_name: Annotated[str, StringConstraints(max_length=200)] | None = None
    mode: Literal["flash", "thinking", "pro", "ultra"] | None = None
    # Provider vocabularies differ (issue #5073): accept any effort token so a
    # model-specific default such as ``max`` can be remembered. The UI checks
    # remembered values against the selected model; the factory enforces
    # declared contracts while preserving legacy direct-request behavior.
    reasoning_effort: Annotated[str, StringConstraints(max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")] | None = None
    # The web app's UI language, synced on sign-in and on every language
    # switch. Scheduled-task IM notices and the IM /connect and /goal replies
    # are written in it; without it they use
    # ``channel_connections.notification_locale``.
    locale: NotificationLocale | None = None
    # The web app's sidebar menu order. ``null`` means the account has no
    # saved layout and the client shows the shipped default. The GET response
    # must keep emitting this key as ``null``: the web app probes key presence
    # to detect an older Gateway that would reject the field with 422.
    nav_layout: NavLayout | None = None


async def _owner(request: Request, expected_user: str) -> str:
    user = await get_current_user_from_request(request)
    if getattr(request.state, "auth_source", None) != AUTH_SOURCE_SESSION:
        raise HTTPException(403, "Preferences require an authenticated browser session")
    owner = str(user.id)
    if owner != expected_user:
        raise HTTPException(409, "The signed-in account changed; reload this page")
    return owner


def _repository() -> UserPreferencesRepository:
    sessions = get_session_factory()
    if sessions is None:
        raise HTTPException(503, "Preference persistence is unavailable")
    return UserPreferencesRepository(sessions)


@router.get("", response_model=Preferences)
async def get_preferences(request: Request, x_expected_user_id: str = Header(...)) -> Preferences:
    owner = await _owner(request, x_expected_user_id)
    stored = await _repository().get(owner)
    # An invalid optional cosmetic setting must not hide the rest of the page.
    valid = {}
    for key, value in stored.items():
        try:
            Preferences.model_validate({key: value})
        except ValidationError:
            continue
        valid[key] = value
    return Preferences(**valid)


@router.patch(
    "",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(_reject_unpaired_surrogates)],
)
async def patch_preferences(body: Preferences, request: Request, x_expected_user_id: str = Header(...)) -> Response:
    owner = await _owner(request, x_expected_user_id)
    await _repository().patch(owner, body.model_dump(exclude_unset=True))
    return Response(status_code=204)
