"""Feishu cards stay within the 30 KB card request body.

Feishu rejects a larger card (230025, "The length of the message content
reaches its limit"). Card text was unbounded and ASCII-escaped, 6 bytes per CJK
character in the card and 7 in the request body, so an answer of about 4,400
CJK characters failed its final patch and the reply fallback alike: the answer
was lost and the running card stayed on its last streamed text.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody, PatchMessageRequest, PatchMessageRequestBody, ReplyMessageRequest, ReplyMessageRequestBody
from lark_oapi.core.json import JSON

from app.channels import feishu as feishu_module
from app.channels.feishu import FEISHU_CARD_MAX_BYTES, FEISHU_MAX_CARDS_PER_REPLY, FeishuChannel, _card_text_budget, _card_text_bytes, _fence_after_line, _split_card_text
from app.channels.feishu_card_interaction import ClarificationCardRequest, build_button_card
from app.channels.message_bus import MessageBus, OutboundMessage
from app.channels.store import JsonChannelStore

pytestmark = pytest.mark.asyncio

_FEISHU_CARD_BODY_LIMIT = 30 * 1024
_REJECTED = SimpleNamespace(success=lambda: False, code=230025, msg="The length of the message content reaches its limit", get_log_id=lambda: "log")


def _body_bytes(request) -> int:
    return len(JSON.marshal(request.request_body).encode("utf-8"))


def _card_text(request) -> str:
    return json.loads(request.request_body.content)["elements"][0]["content"]


class _FeishuApi:
    """Records card requests and rejects any whose body exceeds Feishu's limit."""

    def __init__(self) -> None:
        self.cards: dict[str, str] = {}
        self.replies: list[tuple[str, str]] = []
        self.patches: list[tuple[str, str]] = []
        self.created: list[tuple[str, str]] = []
        self.rejected: list[int] = []
        self.fail_next_reply = 0

    def _admit(self, request) -> bool:
        if _body_bytes(request) > _FEISHU_CARD_BODY_LIMIT:
            self.rejected.append(_body_bytes(request))
            return False
        return True

    def reply(self, request):
        if self.fail_next_reply:
            self.fail_next_reply -= 1
            raise ConnectionError("transient")
        if not self._admit(request):
            return _REJECTED
        card_id = f"card-{len(self.cards) + 1}"
        self.cards[card_id] = _card_text(request)
        self.replies.append((request.message_id, card_id))
        return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id=card_id))

    def patch(self, request):
        if not self._admit(request):
            return _REJECTED
        self.cards[request.message_id] = _card_text(request)
        self.patches.append((request.message_id, _card_text(request)))
        return SimpleNamespace(success=lambda: True)

    def create(self, request):
        if not self._admit(request):
            return _REJECTED
        self.created.append((request.request_body.receive_id, _card_text(request)))
        return SimpleNamespace(success=lambda: True)


@pytest.fixture
def feishu(tmp_path, monkeypatch):
    monkeypatch.setattr("app.channels.base.asyncio.sleep", AsyncMock())
    channel = FeishuChannel(MessageBus(), {"app_id": "offline-test", "app_secret": "offline-test"})
    channel.config["channel_store"] = JsonChannelStore(path=tmp_path / "store.json")
    for name, cls in (
        ("_ReplyMessageRequest", ReplyMessageRequest),
        ("_ReplyMessageRequestBody", ReplyMessageRequestBody),
        ("_PatchMessageRequest", PatchMessageRequest),
        ("_PatchMessageRequestBody", PatchMessageRequestBody),
        ("_CreateMessageRequest", CreateMessageRequest),
        ("_CreateMessageRequestBody", CreateMessageRequestBody),
    ):
        setattr(channel, name, cls)
    api = _FeishuApi()
    channel._api_client = MagicMock()
    channel._api_client.im.v1.message.reply.side_effect = api.reply
    channel._api_client.im.v1.message.patch.side_effect = api.patch
    channel._api_client.im.v1.message.create.side_effect = api.create
    return SimpleNamespace(channel=channel, api=api)


def _outbound(text: str, *, final: bool, source: str | None = "source-1") -> OutboundMessage:
    return OutboundMessage(channel_name="feishu", chat_id="oc-chat", thread_id="thread-1", text=text, is_final=final, thread_ts=source, metadata={"user_id": "ou-user"})


def _long_answer(lines: int = 300) -> str:
    # About 18,000 CJK characters: four cards at the budget.
    return "".join(f"第{index}段：这是一段很长的中文回答，用来测试飞书卡片的大小限制。\n" * 3 for index in range(lines))


@pytest.mark.parametrize("text", ["plain", "中文回答", 'quote " and \\ backslash', "line\nbreak\ttab\r\b\f", "emoji 😀 and 한국어 é", "\x01control\x7f", "lone \ud83d surrogate", "\u2028 separators \u2029"])
async def test_card_text_bytes_match_the_sdk_request_body(text):
    def body(content_text: str) -> int:
        request_body = PatchMessageRequestBody.builder().content(FeishuChannel._build_card_content(content_text)).build()
        return len(JSON.marshal(request_body).encode("utf-8"))

    assert body(text) - body("") == _card_text_bytes(text)


async def test_cjk_card_content_is_not_ascii_escaped():
    content = FeishuChannel._build_card_content("中文")

    assert "中文" in content
    assert json.loads(content)["elements"][0]["content"] == "中文"


async def test_long_text_splits_on_lines_into_cards_that_fit():
    answer = _long_answer()

    cards = _split_card_text(answer)

    assert len(cards) > 1
    assert "".join(cards) == answer
    assert all(card.endswith("\n") for card in cards[:-1])
    for card in cards:
        request = PatchMessageRequest.builder().message_id("card").request_body(PatchMessageRequestBody.builder().content(FeishuChannel._build_card_content(card)).build()).build()
        assert _body_bytes(request) <= FEISHU_CARD_MAX_BYTES


async def test_text_without_line_breaks_still_splits_within_budget():
    answer = "中" * 30_000

    cards = _split_card_text(answer)

    assert "".join(cards) == answer
    assert all(_card_text_bytes(card) <= FEISHU_CARD_MAX_BYTES for card in cards)


async def test_split_is_capped_and_the_last_card_is_clipped():
    cards = _split_card_text("中" * 200_000)

    assert len(cards) == FEISHU_MAX_CARDS_PER_REPLY
    assert cards[-1].endswith("... (truncated)")
    assert all(_card_text_bytes(card) <= FEISHU_CARD_MAX_BYTES for card in cards)


async def test_long_final_answer_continues_in_further_cards(feishu):
    channel, api = feishu.channel, feishu.api
    channel._running_card_ids["source-1"] = "running-card"
    api.cards["running-card"] = "thinking..."
    answer = _long_answer()

    for cut in (len(answer) // 3, 2 * len(answer) // 3):
        await channel.send(_outbound(answer[:cut] + " ▉", final=False))
    await channel.send(_outbound(answer, final=True))

    assert api.rejected == []
    continuation_ids = [card_id for source, card_id in api.replies if source == "source-1"]
    shown = api.cards["running-card"] + "".join(api.cards[card_id] for card_id in continuation_ids)
    assert shown == answer
    assert len(continuation_ids) == len(_split_card_text(answer)) - 1
    assert "source-1" not in channel._running_card_ids


async def test_streamed_update_over_budget_shows_what_fits(feishu):
    channel, api = feishu.channel, feishu.api
    channel._running_card_ids["source-1"] = "running-card"
    answer = _long_answer()

    await channel.send(_outbound(answer + " ▉", final=False))

    assert api.rejected == []
    assert api.replies == []
    shown = api.cards["running-card"]
    assert shown.endswith("\n\n…")
    assert answer.startswith(shown.removesuffix("\n\n…"))


async def test_running_card_created_from_an_oversized_update_fits(feishu):
    channel, api = feishu.channel, feishu.api

    await channel.send(_outbound(_long_answer() + " ▉", final=False))

    assert api.rejected == []
    assert len(api.replies) == 1
    assert channel._running_card_ids["source-1"] == api.replies[0][1]


async def test_retry_does_not_repeat_delivered_cards(feishu):
    channel, api = feishu.channel, feishu.api
    channel._running_card_ids["source-1"] = "running-card"
    answer = _long_answer()
    # The first continuation fails once; the retry resumes from it.
    api.fail_next_reply = 1

    await channel.send(_outbound(answer, final=True))

    continuation_ids = [card_id for _, card_id in api.replies]
    assert len(api.patches) == 1
    assert api.cards["running-card"] + "".join(api.cards[card_id] for card_id in continuation_ids) == answer
    store = channel.config["channel_store"]
    for card_id in continuation_ids:
        assert await store.get_thread_id("feishu", "oc-chat", topic_id=card_id) == "thread-1"


async def test_reply_without_running_card_and_push_without_source_split_too(feishu):
    channel, api = feishu.channel, feishu.api
    answer = _long_answer()

    await channel.send(_outbound(answer, final=True))
    await channel.send(_outbound(answer, final=True, source=None))

    assert api.rejected == []
    assert "".join(api.cards[card_id] for _, card_id in api.replies) == answer
    assert "".join(text for _, text in api.created) == answer


@pytest.mark.parametrize(
    ("text", "expected", "keeps_its_marker"),
    [
        # Feishu only accepts a markdown image whose target is an uploaded image_key;
        # a URL target fails the whole card with 230099 / 11310 (#8407).
        ("see ![chart](https://x.io/a.png) here", "see [chart](https://x.io/a.png) here", False),
        ("![only](https://x.io/a.png)", "[only](https://x.io/a.png)", False),
        ("![a](k) and ![b](k2)", "[a](k) and [b](k2)", False),
        # A title inside the marker is not part of the link target Feishu gets.
        ('![a](https://x.io/a.png "title") tail', "[a](https://x.io/a.png) tail", False),
        # Text without an image marker is untouched.
        ("plain answer", "plain answer", False),
        # Code renders literally in a card, so the shown source must not change.
        ("inline `![a](b)` keeps its marker", "inline `![a](b)` keeps its marker", True),
        ("example ``![a](b)`` and ![c](d)", "example ``![a](b)`` and [c](d)", True),
        ("example ``use ` before ![a](b)`` and ![c](d)", "example ``use ` before ![a](b)`` and [c](d)", True),
        ("unclosed `` before ![c](d)", "unclosed `` before [c](d)", False),
        ("```\n![a](b)\n```", "```\n![a](b)\n```", True),
        ("```md\r\n![a](b)\r\n```\r\ntail ![c](d)", "```md\r\n![a](b)\r\n```\r\ntail [c](d)", True),
        # A snapshot streamed before the closing fence arrives keeps its open block literal.
        ("```\n![a](b)", "```\n![a](b)", True),
        ("```\n![a](b)\n```\ntail ![c](d)", "```\n![a](b)\n```\ntail [c](d)", True),
    ],
)
async def test_card_content_never_sends_a_markdown_image_feishu_cannot_resolve(text: str, expected: str, keeps_its_marker: bool):
    rendered = json.loads(FeishuChannel._build_card_content(text))["elements"][0]["content"]

    assert rendered == expected
    # An unrendered marker inside code is literal text, not an image element.
    assert ("![" in rendered) is keeps_its_marker


async def test_clarification_button_card_rewrites_an_image_in_the_question():
    """The button card is delivered as raw card JSON, so it needs the rewrite too."""
    request = ClarificationCardRequest(
        request_id="r1",
        source="s",
        question="Pick ![chart](https://example.invalid/chart.png)",
        options=("Alpha", "Beta"),
        option_ids=("o1", "o2"),
        callback_token="token",
        context="context ![x](https://example.invalid/x.png)",
    )

    card = json.loads(build_button_card(request))

    markdown = next(element for element in card["elements"] if element["tag"] == "markdown")
    assert markdown["content"] == ("context [x](https://example.invalid/x.png)\n\nPick [chart](https://example.invalid/chart.png)")
    assert "![" not in markdown["content"]


async def test_card_answer_with_an_image_url_still_fits_the_body_limit():
    """An answer carrying an image URL keeps its link and stays within the card body limit."""
    answer = (
        """Look at this:
![chart](https://example.invalid/chart.png)
"""
        + "中文" * 200
    )

    card = FeishuChannel._build_card_content(answer)

    rendered = json.loads(card)["elements"][0]["content"]
    assert "![chart]" not in rendered
    assert "[chart](https://example.invalid/chart.png)" in rendered
    request = PatchMessageRequest.builder().message_id("card").request_body(PatchMessageRequestBody.builder().content(card).build()).build()
    assert _body_bytes(request) <= FEISHU_CARD_MAX_BYTES


def _code_answer(info: str = "python", marker: str = "```", indent: str = "", lines: int = 4000, tail: str = "after text **bold**\n") -> str:
    code = "\n".join(f"{indent}x{i} = {i}" for i in range(lines))
    return f"intro\n{indent}{marker}{info}\n{code}\n{indent}{marker}\n{tail}"


def _fence_lines(card: str, marker: str = "```") -> list[str]:
    return [line for line in card.splitlines() if line.strip().startswith(marker[0] * 3)]


async def test_split_inside_a_code_block_closes_and_reopens_it():
    answer = _code_answer()

    cards = _split_card_text(answer)

    assert len(cards) == 3
    # Every card is balanced, so each one renders its part as code and the text after the block as text.
    assert [len(_fence_lines(card)) for card in cards] == [2, 2, 2]
    assert cards[0].startswith("intro\n```python\n")
    assert all(card.endswith("\n```") for card in cards[:-1])
    assert all(card.startswith("```python\n") for card in cards[1:])
    assert cards[-1].endswith("```\nafter text **bold**\n")
    assert all(_card_text_bytes(card) <= _card_text_budget() for card in cards)


@pytest.mark.parametrize(
    ("marker", "info", "indent"),
    [("```", "python", ""), ("````", "markdown", ""), ("~~~", "sh", ""), ("```", 'json title="a b"', "  "), ("```", "", "")],
)
async def test_every_card_reopens_the_block_with_its_own_fence(marker, info, indent):
    cards = _split_card_text(_code_answer(info=info, marker=marker, indent=indent))

    assert len(cards) > 1
    opener = f"{indent}{marker}{info}"
    assert all(card.startswith(opener + "\n") for card in cards[1:])
    assert all(card.endswith("\n" + marker) for card in cards[:-1])


async def test_the_fence_lines_are_the_only_text_the_split_adds():
    answer = _code_answer()

    cards = _split_card_text(answer)

    rebuilt = cards[0][: -len("```")] + "".join(card[len("```python\n") : -len("```")] for card in cards[1:-1]) + cards[-1][len("```python\n") :]
    assert rebuilt == answer


async def test_triple_backticks_inside_a_line_do_not_open_a_block():
    answer = "".join(f"line {index}: use ```code``` here, then `x`\n" for index in range(2000)) * 2

    cards = _split_card_text(answer)

    assert len(cards) > 1
    assert "".join(cards) == answer


async def test_block_left_unclosed_by_the_text_stays_unclosed_in_the_last_card():
    answer = "```python\n" + "\n".join(f"x{i} = {i}" for i in range(4000)) + "\n"

    cards = _split_card_text(answer)

    assert len(cards) > 1
    assert all(card.endswith("\n```") for card in cards[:-1])
    assert cards[-1].startswith("```python\n")
    assert not cards[-1].rstrip().endswith("```")


async def test_one_line_longer_than_a_card_inside_a_block_is_split_and_closed():
    answer = "```text\n" + "y" * 60_000 + "\n```\n"

    cards = _split_card_text(answer)

    assert len(cards) > 2
    assert all(card.startswith("```text\n") for card in cards[1:])
    assert all(card.endswith("\n```") for card in cards[:-1])
    assert all(_card_text_bytes(card) <= _card_text_budget() for card in cards)
    assert "".join(card.removeprefix("```text\n").removesuffix("\n```") for card in cards).replace("```text\n", "").count("y") == 60_000


@pytest.mark.parametrize("padding", range(0, 50))
async def test_a_split_never_leaves_an_empty_code_block(padding):
    # Slide the start of the block across the card boundary so that the cut falls
    # right after the opener, and right before the closing line, for some padding.
    filler = "".join("a" * 20 + "\n" for _ in range(padding))
    head = "p" * 24_500
    for answer in (
        head[: -padding * 3 - 100] + "\n" + filler + "```python\nx = 1\n```\ntail\n" * 3,
        "```python\n" + "z" * 24_300 + "\n" + filler + "x = 1\n```\ntail\n",
    ):
        for card in _split_card_text(answer):
            assert "```python\n```" not in card


def _open_after(card: str):
    """The block a plain Markdown reader still has open at the end of *card* alone."""
    state = None
    for line in card.splitlines(keepends=True):
        state = _fence_after_line(state, line)
    return state


async def test_a_hard_split_inside_a_block_keeps_the_closing_fence_whole():
    # The code line fits a card, the synthetic closing line does not: the cut must
    # fall inside the code, not run on into the original closing fence.
    answer = "```text\r\n" + "x" * 24_391 + "\r\n```\r\nafter **bold**\n"

    cards = _split_card_text(answer)

    assert [_open_after(card) for card in cards] == [None, None]
    assert cards[1] == "```text\nx\r\n```\r\nafter **bold**\n"
    assert cards[0].endswith("\n```")
    assert cards[0].removesuffix("\n```") + cards[1].removeprefix("```text\n") == answer
    assert all(_card_text_bytes(card) <= _card_text_budget() for card in cards)


@pytest.mark.parametrize("offset", range(-3, 4))
async def test_a_cut_inside_a_line_never_turns_inline_backticks_into_a_fence(offset):
    # No fenced block here, only a line holding three backticks. Wherever the cut
    # falls around them, no card may start (or end) a block the source never had.
    head = "a" * (_card_text_budget() + offset)
    answer = head + "```python\n" + "regular **prose**\n" * 2_000

    cards = _split_card_text(answer)

    assert len(cards) > 2
    assert "".join(cards) == answer
    assert [_open_after(card) for card in cards] == [None] * len(cards)


@pytest.mark.parametrize("offset", range(-6, 3))
async def test_a_cut_before_trailing_backticks_inside_a_block_does_not_close_it(offset):
    opener = "```text\n"
    # The first line of the block ends in three backticks, and the first card is
    # cut right before them for some offset.
    line = "y" * (_card_text_budget() - len(opener) - len("\n```") + offset) + "```\n"
    answer = opener + line + "more code\n```\ntail\n"

    cards = _split_card_text(answer)

    assert len(cards) > 1
    assert [_open_after(card) for card in cards] == [None] * len(cards)
    rebuilt = cards[0].removesuffix("\n```") + "".join(card.removeprefix(opener).removesuffix("\n```") for card in cards[1:-1]) + cards[-1].removeprefix(opener)
    assert rebuilt == answer


@pytest.mark.parametrize("seed", range(40))
async def test_random_replies_split_into_balanced_cards_within_budget(seed):
    import random

    rng = random.Random(seed)
    pieces = ["```python\n", "```\n", "~~~\n", "    ```sh\r\n", "text **bold** ```x```\n", "tail```\n", "\n", "`\n", "漢字" * 40 + "\n", "x" * 5_000, "y" * 40_000 + "\n", "z = 1\r\n"]
    answer = "".join(rng.choice(pieces) for _ in range(rng.randint(20, 120)))

    cards = _split_card_text(answer)

    assert all(_card_text_bytes(card) <= _card_text_budget() for card in cards)
    if len(cards) < FEISHU_MAX_CARDS_PER_REPLY:
        # Every card but the last is balanced; the last one ends as the reply does.
        assert [_open_after(card) for card in cards[:-1]] == [None] * (len(cards) - 1)
        assert (_open_after(cards[-1]) is None) == (_open_after(answer) is None)


async def test_an_oversized_line_is_not_measured_from_its_start_for_every_card(monkeypatch):
    measured: list[int] = []
    real = feishu_module._card_text_bytes
    monkeypatch.setattr(feishu_module, "_card_text_bytes", lambda text: measured.append(len(text)) or real(text))
    budget = _card_text_budget()
    answer = "a" * (budget * 4)

    cards = _split_card_text(answer)

    assert len(cards) == 4
    # Only the check that the reply needs splitting looks at the whole text; each
    # card then measures at most one card's worth of the line.
    assert len([size for size in measured if size > budget]) == 1


async def test_an_unchanged_fence_opener_is_measured_once(monkeypatch):
    info = "p" * 12_000
    measured: list[str] = []
    real = feishu_module._card_text_bytes
    monkeypatch.setattr(feishu_module, "_card_text_bytes", lambda text: measured.append(text) or real(text))
    answer = f"```{info}\n" + "x\n" * 3_200 + "```\n" + "t" * 25_000

    cards = _split_card_text(answer)

    assert len(cards) > 1
    # Before, every line of the block measured the opener again (over 3,200 times).
    opener_measurements = [text for text in measured if info in text]
    assert len(opener_measurements) <= 4


async def test_clipped_last_card_keeps_the_block_open_it_continues():
    answer = "```python\n" + "\n".join(f"x{i} = {i}" for i in range(60_000)) + "\n```\n"

    cards = _split_card_text(answer)

    assert len(cards) == FEISHU_MAX_CARDS_PER_REPLY
    assert all(card.startswith("```python\n") for card in cards)
    assert cards[-1].endswith("... (truncated)")
    assert all(_card_text_bytes(card) <= _card_text_budget() for card in cards)


async def test_long_final_answer_with_a_code_block_reaches_feishu_as_balanced_cards(feishu):
    channel, api = feishu.channel, feishu.api
    channel._running_card_ids["source-1"] = "running-card"
    api.cards["running-card"] = "thinking..."

    await channel.send(_outbound(_code_answer(), final=True))

    assert api.rejected == []
    continuation_ids = [card_id for source, card_id in api.replies if source == "source-1"]
    shown = [api.cards["running-card"]] + [api.cards[card_id] for card_id in continuation_ids]
    assert len(shown) == 3
    assert [len(_fence_lines(card)) for card in shown] == [2, 2, 2]
