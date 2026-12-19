"""Regressions for the skill-creator eval review viewer."""

import json
import runpy
from html.parser import HTMLParser
from pathlib import Path

import pytest

VIEWER_SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "skills/public/skill-creator/eval-viewer/generate_review.py"
)


@pytest.fixture
def review_viewer():
    return runpy.run_path(str(VIEWER_SCRIPT))


class ScriptBlocks(HTMLParser):
    """Collect the text of every script element, as a browser would read it."""

    def __init__(self):
        super().__init__()
        self.blocks: list[str] = []
        self._open = False
        self._buffer: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._open = True
            self._buffer = []

    def handle_endtag(self, tag):
        if tag == "script" and self._open:
            self.blocks.append("".join(self._buffer))
            self._open = False

    def handle_data(self, data):
        if self._open:
            self._buffer.append(data)


def embedded_data(page: str) -> dict:
    """Return the viewer's data payload as the page's own script would see it."""
    parser = ScriptBlocks()
    parser.feed(page)
    blocks = [block for block in parser.blocks if "const EMBEDDED_DATA" in block]
    assert len(blocks) == 1, "the page must keep one data script"
    payload = blocks[0].split("const EMBEDDED_DATA = ", 1)[1]
    value, end = json.JSONDecoder().raw_decode(payload)
    assert payload[end:].lstrip().startswith(";"), "the payload must end before the next statement"
    return value


def write_run(workspace: Path, text: str) -> None:
    outputs = workspace / "eval-1" / "with_skill" / "outputs"
    outputs.mkdir(parents=True)
    (outputs / "page.html").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "text",
    ["<script>alert(1)</script>", "<!-- comment -->", "a & b > c"],
    ids=["closing-script-tag", "html-comment", "bare-entities"],
)
def test_embedded_output_keeps_the_data_script_intact(tmp_path, review_viewer, text):
    """An output that carries HTML must not truncate the viewer's data script."""
    write_run(tmp_path, text)

    page = review_viewer["generate_html"](review_viewer["find_runs"](tmp_path), "demo")

    assert embedded_data(page)["runs"][0]["outputs"][0]["content"] == text
