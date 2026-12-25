"""Offline unit tests for video-generation prompt preflight validator."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO_ROOT / "skills" / "public" / "video-generation"
PREFLIGHT_PATH = SKILL_DIR / "scripts" / "preflight.py"
TEMPLATE_PATH = SKILL_DIR / "templates" / "commercial-short-ad.md"


def _load_preflight():
    spec = importlib.util.spec_from_file_location("video_generation_preflight", PREFLIGHT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["video_generation_preflight"] = module
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


preflight = _load_preflight()


def _extract_worked_example() -> str:
    content = TEMPLATE_PATH.read_text(encoding="utf-8-sig")
    blocks = re.findall(r"```text\r?\n(.*?)\r?\n```", content, re.DOTALL)
    assert len(blocks) >= 2, "Expected template block and worked example block in commercial-short-ad.md"
    return blocks[-1]


def test_worked_example_in_template_passes_preflight():
    example = _extract_worked_example()
    result = preflight.validate_prompt(example, image_count=2, expected_duration=15)
    assert result.ok, f"Expected worked example to pass, got errors: {result.errors}"
    assert result.warnings == ()
    assert result.shot_count == 8
    assert result.caption_count == 2


def test_multi_shot_short_clip_passes_without_15s_shot_warning():
    prompt = """CHARACTER DIRECTION
A creator in a clean linen shirt at a sunlit studio desk, relaxed posture.
REFERENCE MAP
@Image 1 = hero ceramic mug front angle
ENVIRONMENT
Bright modern kitchen counter at morning, soft window light, clean editorial grade.
AUDIO DIRECTION
Continuous original BGM at 120 BPM, warm acoustic guitar groove, playing from 0s to 6s. SPEECH INVENTORY: 0 on-camera lip-synced lines and 0 voiceover lines.
SHOT LIST
0s-3s (shot 1, cut on downbeat of bar 1): 35mm slow push-in as steam rises from the ceramic mug @Image 1 in soft window light. (music: acoustic groove enters) <gentle pour>
3s-6s (shot 2, cut on downbeat of bar 3): 50mm locked-off hero frame of @Image 1 on the counter, sunlit shadow behind. 【Brew slower】 (music: melody resolves on final downbeat)
CONTINUITY AND PRODUCT CONSISTENCY
Keep the matte ceramic finish and proportions of @Image 1 identical in both shots.
"""
    result = preflight.validate_prompt(prompt, image_count=1, expected_duration=6)
    assert result.ok, f"Unexpected errors: {result.errors}"
    assert result.warnings == ()
    assert result.shot_count == 2
    assert result.caption_count == 1


def test_auto_duration_skips_end_time_check():
    example = _extract_worked_example()
    result = preflight.validate_prompt(example, image_count=2, expected_duration=-1)
    assert result.ok
    assert result.shot_count == 8


def test_blocks_banned_terms_camera_brands_negative_music_and_emoji():
    example = _extract_worked_example()
    bad = example.replace("Kodak Portra 400", "ARRI Alexa 8K stunning masterpiece 唯美 🔥").replace("(music: groove continues)", "(music: no music, ambient only)")
    result = preflight.validate_prompt(bad, image_count=2, expected_duration=15)
    assert not result.ok
    joined = "\n".join(result.errors).lower()
    assert "arri" in joined
    assert "8k" in joined
    assert "stunning" in joined
    assert "唯美" in joined
    assert "no music" in joined
    assert "emoji" in joined

    for symbol in ("🇺🇸", "✨", "\ufe0f"):
        sym_res = preflight.validate_prompt(example.replace("Kodak Portra 400", f"Kodak Portra 400 {symbol}"), image_count=2, expected_duration=15)
        assert not sym_res.ok
        assert any("emoji" in err.lower() for err in sym_res.errors)


def test_rejects_json_markdown_bullets_empty_and_duplicate_sections():
    assert not preflight.validate_prompt("").ok

    json_res = preflight.validate_prompt('{"prompt": "hello"}')
    assert not json_res.ok
    assert any("not JSON" in err for err in json_res.errors)

    example = _extract_worked_example()
    bullet_res = preflight.validate_prompt(
        example.replace("0s-2s (shot 1", "- 0s-2s (shot 1"),
        image_count=2,
        expected_duration=15,
    )
    assert not bullet_res.ok
    assert any("not Markdown list or JSON" in err for err in bullet_res.errors)

    dup_res = preflight.validate_prompt(example + "\nENVIRONMENT\nExtra section\n", image_count=2, expected_duration=15)
    assert not dup_res.ok
    assert any("Duplicate section header: ENVIRONMENT" in err for err in dup_res.errors)


def test_blocks_timecode_gap_wrong_duration_and_missing_music_cue():
    example = _extract_worked_example()
    bad_time = example.replace("12s-15s", "13s-16s")
    res = preflight.validate_prompt(bad_time, image_count=2, expected_duration=15)
    assert not res.ok
    joined = "\n".join(res.errors)
    assert "timecode gap/overlap" in joined
    assert "ends at 16s, expected 15s" in joined

    no_cue = example.replace("(music: groove continues)", "")
    res2 = preflight.validate_prompt(no_cue, image_count=2, expected_duration=15)
    assert not res2.ok
    assert any("missing a '(music: ...)' cue" in err for err in res2.errors)

    # An ordinary parenthesized camera direction must not satisfy the required music cue.
    camera_paren = example.replace("(music: kick and sub bass enter on the downbeat)", "(low angle)")
    res3 = preflight.validate_prompt(camera_paren, image_count=2, expected_duration=15)
    assert not res3.ok
    assert any("Shot 1 (0s-2s) is missing a '(music: ...)' cue" in err for err in res3.errors)

    # A music label inside a visible caption does not count as a shot music cue.
    caption_spoof = example.replace("(music: groove continues)", "【(music: fake)】")
    res4 = preflight.validate_prompt(caption_spoof, image_count=2, expected_duration=15)
    assert not res4.ok
    assert any("missing a '(music: ...)' cue" in err for err in res4.errors)


def test_blocks_missing_unused_and_out_of_range_image_references():
    example = _extract_worked_example()
    missing_third = preflight.validate_prompt(example, image_count=3, expected_duration=15)
    assert not missing_third.ok
    joined = "\n".join(missing_third.errors)
    assert "REFERENCE MAP is missing declaration(s): @Image 3" in joined
    assert "SHOT LIST must reference every image at least once; missing: @Image 3" in joined

    out_of_range = preflight.validate_prompt(example, image_count=1, expected_duration=15)
    assert not out_of_range.ok
    assert any("Out-of-range image reference(s)" in err and "@Image 2" in err for err in out_of_range.errors)


def test_blocks_caption_count_and_en_zh_budget_overflow():
    example = _extract_worked_example()
    over_en = example.replace(
        "【Morning, on repeat】",
        "【This caption definitely has way too many words inside】",
    )
    res_en = preflight.validate_prompt(over_en, image_count=2, expected_duration=15)
    assert not res_en.ok
    assert any("exceeds English budget" in err for err in res_en.errors)

    over_zh = example.replace("【Morning, on repeat】", "【这是一段明显超过十个字的中文标题文案】")
    res_zh = preflight.validate_prompt(over_zh, image_count=2, expected_duration=15)
    assert not res_zh.ok
    assert any("exceeds Chinese budget" in err for err in res_zh.errors)

    too_many = example.replace("<whoosh>", "<whoosh> 【Extra one】 【Extra two】")
    res_count = preflight.validate_prompt(too_many, image_count=2, expected_duration=15)
    assert not res_count.ok
    assert any("Too many captions" in err for err in res_count.errors)


def test_counts_accented_unicode_words_as_single_words_while_preserving_cjk_budget():
    example = _extract_worked_example()

    # Exact 6-word accented English caption (NFC and NFD) must pass the 6-word caption budget.
    for accented_six in (
        "【Crème brûlée with fresh summer berries】",
        "【Cre\u0300me bru\u0302le\u0301e with fresh summer berries】",
    ):
        ok_prompt = example.replace("【Morning, on repeat】", accented_six)
        res_ok = preflight.validate_prompt(ok_prompt, image_count=2, expected_duration=15)
        assert res_ok.ok, f"Expected 6-word accented caption to pass, got: {res_ok.errors}"

    # Adding a 7th word must report 7 words, not split accented words into extra tokens.
    over_accented = example.replace("【Morning, on repeat】", "【Crème brûlée with fresh ripe summer berries】")
    res_over = preflight.validate_prompt(over_accented, image_count=2, expected_duration=15)
    assert not res_over.ok
    assert any("exceeds English budget of 6 words (7)" in err for err in res_over.errors)

    # Accented words in voiceover also count as single words.
    vo_prompt = example.replace(
        "SPEECH INVENTORY: 0 on-camera lip-synced lines and 0 voiceover lines.",
        "SPEECH INVENTORY: 0 on-camera lip-synced lines and 1 voiceover lines.",
    ).replace(
        "(music: groove continues, plucked synth melody)",
        "Voiceover: Café crème brûlée résumé naïve façade jalapeño über entrée soufflé éclair protégé cliché touché fiancée soirée matinée attaché (music: groove continues, plucked synth melody)",
    )
    res_vo = preflight.validate_prompt(vo_prompt, image_count=2, expected_duration=15)
    assert res_vo.ok, f"Expected 18 accented spoken words to pass, got: {res_vo.errors}"

    # Mixed Chinese + Latin caption still enforces the Chinese character budget separately.
    mixed_zh_ok = example.replace("【Morning, on repeat】", "【Aeris 轻盈开跑】")
    assert preflight.validate_prompt(mixed_zh_ok, image_count=2, expected_duration=15).ok


def test_blocks_speech_inventory_violations_and_budget_overflow():
    example = _extract_worked_example()

    missing_inv = example.replace("SPEECH INVENTORY: 0 on-camera lip-synced lines and 0 voiceover lines.", "")
    res_missing = preflight.validate_prompt(missing_inv, image_count=2, expected_duration=15)
    assert not res_missing.ok
    assert any("SPEECH INVENTORY:" in err for err in res_missing.errors)

    stray_braces = example.replace("<whoosh>", "<whoosh> {unwanted}")
    res_braces = preflight.validate_prompt(stray_braces, image_count=2, expected_duration=15)
    assert not res_braces.ok
    assert any("Curly braces" in err for err in res_braces.errors)

    # Declaring 0 speech lines must also reject unbraced Voiceover: and On-camera dialogue segments.
    zero_vo = example.replace(
        "(music: groove continues, plucked synth melody)",
        "Voiceover: Feel every morning stride. (music: groove continues, plucked synth melody)",
    )
    res_zero_vo = preflight.validate_prompt(zero_vo, image_count=2, expected_duration=15)
    assert not res_zero_vo.ok
    assert any("Spoken dialogue or voiceover segments must be omitted" in err for err in res_zero_vo.errors)

    zero_dlg = example.replace(
        "(music: groove continues, plucked synth melody)",
        "On-camera dialogue (lip-synced): Ready to run. (music: groove continues, plucked synth melody)",
    )
    res_zero_dlg = preflight.validate_prompt(zero_dlg, image_count=2, expected_duration=15)
    assert not res_zero_dlg.ok
    assert any("Spoken dialogue or voiceover segments must be omitted" in err for err in res_zero_dlg.errors)

    # Dialogue-only inventory (1 on-camera, 0 voiceover) must pass with on-camera dialogue alone
    # and fail when an extra Voiceover: segment is added.
    dialogue_only_ok = example.replace(
        "SPEECH INVENTORY: 0 on-camera lip-synced lines and 0 voiceover lines.",
        "SPEECH INVENTORY: 1 on-camera lip-synced line and 0 voiceover lines.",
    ).replace(
        "(music: groove continues, plucked synth melody)",
        "On-camera dialogue (lip-synced): {Ready to run.} (music: groove continues, plucked synth melody)",
    )
    assert preflight.validate_prompt(dialogue_only_ok, image_count=2, expected_duration=15).ok

    dialogue_with_extra_vo = dialogue_only_ok.replace(
        "(music: filter lift begins)",
        "Voiceover: {Go now.} (music: filter lift begins)",
    )
    res_extra_vo = preflight.validate_prompt(dialogue_with_extra_vo, image_count=2, expected_duration=15)
    assert not res_extra_vo.ok
    assert any("Voiceover segments must be omitted" in err for err in res_extra_vo.errors)

    # Voiceover-only inventory (0 on-camera, 1 voiceover) must reject extra On-camera dialogue.
    vo_with_extra_dlg = (
        example.replace(
            "SPEECH INVENTORY: 0 on-camera lip-synced lines and 0 voiceover lines.",
            "SPEECH INVENTORY: 0 on-camera lip-synced lines and 1 voiceover lines.",
        )
        .replace(
            "(music: groove continues, plucked synth melody)",
            "Voiceover: {Feel every stride.} (music: groove continues, plucked synth melody)",
        )
        .replace(
            "(music: filter lift begins)",
            "On-camera dialogue (lip-synced): {Let's go.} (music: filter lift begins)",
        )
    )
    res_extra_dlg = preflight.validate_prompt(vo_with_extra_dlg, image_count=2, expected_duration=15)
    assert not res_extra_dlg.ok
    assert any("On-camera dialogue segments must be omitted" in err for err in res_extra_dlg.errors)

    over_vo = example.replace(
        "SPEECH INVENTORY: 0 on-camera lip-synced lines and 0 voiceover lines.",
        "SPEECH INVENTORY: 0 on-camera lip-synced lines and 1 voiceover lines.",
    ).replace(
        "(music: groove continues, plucked synth melody)",
        "Voiceover: one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen (music: groove continues, plucked synth melody)",
    )
    res_vo = preflight.validate_prompt(over_vo, image_count=2, expected_duration=15)
    assert not res_vo.ok
    assert any("Spoken lines exceed English budget" in err for err in res_vo.errors)


def test_ignores_speech_markers_inside_captions_and_sfx():
    example = _extract_worked_example()

    # A visible caption containing "Voiceover:" must not trigger zero-speech failure.
    zero_with_caption = example.replace("【Morning, on repeat】", "【Voiceover: Sound on】")
    res_zero = preflight.validate_prompt(zero_with_caption, image_count=2, expected_duration=15)
    assert res_zero.ok, f"Expected caption with 'Voiceover:' to pass zero-speech check, got: {res_zero.errors}"

    # Caption "【Voiceover: Sound on】" alongside a separate 16-word voiceover must not
    # capture following camera directions as speech.
    with_vo_and_caption = (
        example.replace(
            "SPEECH INVENTORY: 0 on-camera lip-synced lines and 0 voiceover lines.",
            "SPEECH INVENTORY: 0 on-camera lip-synced lines and 1 voiceover lines.",
        )
        .replace(
            "【Morning, on repeat】",
            "【Voiceover: Sound on】",
        )
        .replace(
            "<light footsteps>",
            "<Voiceover: ambient hush>",
        )
        .replace(
            "(music: groove continues, plucked synth melody)",
            "Voiceover: Run lighter every single morning with breathable knit comfort built for steady city miles today (music: groove continues, plucked synth melody)",
        )
    )
    res_both = preflight.validate_prompt(with_vo_and_caption, image_count=2, expected_duration=15)
    assert res_both.ok, f"Expected caption/SFX markers to be ignored while counting 16-word voiceover, got: {res_both.errors}"


def test_counts_speech_continuing_after_parenthetical_directions():
    example = _extract_worked_example().replace(
        "SPEECH INVENTORY: 0 on-camera lip-synced lines and 0 voiceover lines.",
        "SPEECH INVENTORY: 0 on-camera lip-synced lines and 1 voiceover lines.",
    )

    # Parenthetical direction must not truncate subsequent spoken words.
    overflow_after_paren = example.replace(
        "(music: groove continues, plucked synth melody)",
        f"Voiceover: Buy (pause) {' '.join(['shoes'] * 40)} (music: groove continues, plucked synth melody)",
    )
    res_overflow = preflight.validate_prompt(overflow_after_paren, image_count=2, expected_duration=15)
    assert not res_overflow.ok
    assert any("Spoken lines exceed English budget" in err and "(41)" in err for err in res_overflow.errors)

    # Words inside parenthetical directions, SFX, and captions are excluded from speech budget.
    within_budget = example.replace(
        "(music: groove continues, plucked synth melody)",
        "Voiceover: Buy (pause briefly here with calm tone) this (softly) light runner today (music: groove continues, plucked synth melody) <soft click>",
    )
    res_ok = preflight.validate_prompt(within_budget, image_count=2, expected_duration=15)
    assert res_ok.ok, f"Expected valid voiceover with parentheticals to pass, got: {res_ok.errors}"

    # Braced speech still counts words after internal parenthetical directions.
    braced_overflow = example.replace(
        "(music: groove continues, plucked synth melody)",
        f"Voiceover: {{Buy (pause) {' '.join(['shoes'] * 18)}}} she smiles (music: groove continues, plucked synth melody)",
    )
    res_braced_over = preflight.validate_prompt(braced_overflow, image_count=2, expected_duration=15)
    assert not res_braced_over.ok
    assert any("Spoken lines exceed English budget" in err and "(19)" in err for err in res_braced_over.errors)

    braced_ok = example.replace(
        "(music: groove continues, plucked synth melody)",
        "Voiceover: {Feel (pause) every stride} she walks into light (music: groove continues, plucked synth melody)",
    )
    res_braced_ok = preflight.validate_prompt(braced_ok, image_count=2, expected_duration=15)
    assert res_braced_ok.ok, f"Expected braced voiceover with parenthetical to pass, got: {res_braced_ok.errors}"

    # Full-width Chinese parenthetical directions do not truncate Chinese speech counting.
    zh_overflow = example.replace(
        "(music: groove continues, plucked synth melody)",
        f"Voiceover: 轻盈开跑（停顿）{'每一步都很舒服' * 6} (music: groove continues, plucked synth melody)",
    )
    res_zh = preflight.validate_prompt(zh_overflow, image_count=2, expected_duration=15)
    assert not res_zh.ok
    assert any("Spoken lines exceed Chinese budget" in err for err in res_zh.errors)


def test_keeps_quoted_speech_labels_inside_braced_utterance():
    explainer = """CHARACTER DIRECTION
A host in a dark crewneck at a clean studio desk, steady posture.
REFERENCE MAP
@Image 1 = editor workspace screenshot showing audio track controls
ENVIRONMENT
Softly lit studio desk with a monitor showing the editor interface, clean editorial grade.
AUDIO DIRECTION
Continuous original BGM at 120 BPM, light synth pulse playing from 0s to 6s. SPEECH INVENTORY: 0 on-camera lip-synced lines and 1 voiceover line.
SHOT LIST
0s-3s (shot 1, cut on downbeat of bar 1): 35mm slow push-in on the editor timeline @Image 1 in soft window light. Voiceover: {Select the "On-camera dialogue:" field in the editor.} (music: pulse enters) <soft click>
3s-6s (shot 2, cut on downbeat of bar 3): 50mm locked-off hero screen @Image 1 highlighting the saved track. 【Clean voiceover】 (music: resolves on final downbeat)
CONTINUITY AND PRODUCT CONSISTENCY
Keep the editor layout and typography of @Image 1 consistent across both shots.
"""
    res_ok = preflight.validate_prompt(explainer, image_count=1, expected_duration=6)
    assert res_ok.ok, f"Expected quoted category label inside braced voiceover to pass, got: {res_ok.errors}"

    # A genuine second marker after the closing brace (braced or unbraced) must still fail.
    for extra in (
        'Voiceover: {Select the "On-camera dialogue:" field in the editor.} On-camera dialogue (lip-synced): {Ready.}',
        'Voiceover: {Select the "On-camera dialogue:" field in the editor.} On-camera dialogue: Ready.',
    ):
        with_second_marker = explainer.replace(
            'Voiceover: {Select the "On-camera dialogue:" field in the editor.}',
            extra,
        )
        res_fail = preflight.validate_prompt(with_second_marker, image_count=1, expected_duration=6)
        assert not res_fail.ok
        assert any("On-camera dialogue segments must be omitted" in err for err in res_fail.errors)

    # Symmetric case: quoted "Voiceover:" inside braced on-camera dialogue passes,
    # while a genuine Voiceover: marker after the closing brace still fails.
    dialogue_explainer = explainer.replace(
        "SPEECH INVENTORY: 0 on-camera lip-synced lines and 1 voiceover line.",
        "SPEECH INVENTORY: 1 on-camera lip-synced line and 0 voiceover lines.",
    ).replace(
        'Voiceover: {Select the "On-camera dialogue:" field in the editor.}',
        'On-camera dialogue (lip-synced): {Open the "Voiceover:" panel first.}',
    )
    res_dlg_ok = preflight.validate_prompt(dialogue_explainer, image_count=1, expected_duration=6)
    assert res_dlg_ok.ok, f"Expected quoted 'Voiceover:' inside braced dialogue to pass, got: {res_dlg_ok.errors}"

    dialogue_with_real_vo = dialogue_explainer.replace(
        'On-camera dialogue (lip-synced): {Open the "Voiceover:" panel first.}',
        'On-camera dialogue (lip-synced): {Open the "Voiceover:" panel first.} Voiceover: {Go now.}',
    )
    res_dlg_fail = preflight.validate_prompt(dialogue_with_real_vo, image_count=1, expected_duration=6)
    assert not res_dlg_fail.ok
    assert any("Voiceover segments must be omitted" in err for err in res_dlg_fail.errors)

    # Words continuing after a quoted label inside braces still count toward the 18-word speech budget.
    overflow_inside_braces = explainer.replace(
        'Voiceover: {Select the "On-camera dialogue:" field in the editor.}',
        f'Voiceover: {{Select the "On-camera dialogue:" {" ".join(["field"] * 17)}}}',
    )
    res_overflow = preflight.validate_prompt(overflow_inside_braces, image_count=1, expected_duration=6)
    assert not res_overflow.ok
    assert any("Spoken lines exceed English budget" in err for err in res_overflow.errors)

    # An unclosed brace on shot 1 must not swallow a genuine disallowed marker on shot 2.
    unclosed_then_next_shot = explainer.replace(
        'Voiceover: {Select the "On-camera dialogue:" field in the editor.}',
        "Voiceover: {Select the audio panel",
    ).replace(
        "(music: resolves on final downbeat)",
        "On-camera dialogue (lip-synced): {Hidden.} (music: resolves on final downbeat)",
    )
    res_unclosed = preflight.validate_prompt(unclosed_then_next_shot, image_count=1, expected_duration=6)
    assert not res_unclosed.ok
    assert any("On-camera dialogue segments must be omitted" in err for err in res_unclosed.errors)


def test_template_track_b_carries_preflight_duration_and_image_count_to_provider():
    template_text = TEMPLATE_PATH.read_text(encoding="utf-8")
    track_b = template_text.split("Step 6: Track B", 1)[1]
    assert "BYTEPLUS_AGENTPLAN_VIDEO_DURATION" in track_b
    assert "MINIMAX_VIDEO_DURATION" in track_b
    assert "MINIMAX_VIDEO_RESOLUTION" in track_b
    assert "MiniMax-Hailuo-2.3" in track_b
    assert "768P" in track_b
    assert "1080P" in track_b
    assert "--image-count" in track_b
    assert "--reference-images" in track_b
    assert "first_frame_image" in track_b
    assert "--image-count 1" in track_b
    assert "Gemini" in track_b
    assert "aspect_ratio" in track_b
    assert "--duration -1" in track_b
    assert "5–10s each" not in track_b


def test_rejects_invalid_numeric_parameters():
    example = _extract_worked_example()
    with pytest.raises(ValueError, match="image_count"):
        preflight.validate_prompt(example, image_count=-1)
    with pytest.raises(ValueError, match="expected_duration"):
        preflight.validate_prompt(example, expected_duration=0)
    with pytest.raises(ValueError, match="expected_duration"):
        preflight.validate_prompt(example, expected_duration=-2)


def test_cli_block_warn_json_and_error_exit_codes(tmp_path, capsys):
    bad_prompt = tmp_path / "bad.txt"
    bad_prompt.write_text("SHOT LIST\nnot a valid shot", encoding="utf-8")

    rc_block = preflight.main(["--prompt-file", str(bad_prompt), "--mode", "block"])
    captured = capsys.readouterr()
    assert rc_block == 1
    assert "ERROR:" in captured.err

    rc_warn = preflight.main(["--prompt-file", str(bad_prompt), "--mode", "warn"])
    captured = capsys.readouterr()
    assert rc_warn == 0
    assert "ERROR:" in captured.err

    good_prompt = tmp_path / "good.txt"
    good_prompt.write_text(_extract_worked_example(), encoding="utf-8")
    rc_json = preflight.main(["--prompt-file", str(good_prompt), "--image-count", "2", "--duration", "15", "--json"])
    captured = capsys.readouterr()
    assert rc_json == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["shot_count"] == 8
    assert payload["caption_count"] == 2

    assert preflight.main(["--prompt-file", str(tmp_path / "missing.txt")]) == 1
    assert preflight.main(["--prompt-file", str(good_prompt), "--image-count", "-1"]) == 1
    assert preflight.main(["--prompt-file", str(good_prompt), "--duration", "0"]) == 1


def test_video_generation_skill_scripts_preserve_skillscan_hygiene():
    preflight_src = (SKILL_DIR / "scripts" / "preflight.py").read_text(encoding="utf-8")
    assert "subprocess" not in preflight_src
    assert "shell=True" not in preflight_src

    for rel in (
        "SKILL.md",
        "AGENTS.md",
        "templates/commercial-short-ad.md",
        "scripts/preflight.py",
        "scripts/stitch.sh",
    ):
        raw = (SKILL_DIR / rel).read_bytes()
        assert b"\x00" not in raw
        text = raw.decode("utf-8")
        for token_prefix in ("AKIA", "AKLT", "ghp_", "AIza"):
            assert token_prefix not in text, f"Unexpected credential-like prefix {token_prefix!r} in {rel}"
