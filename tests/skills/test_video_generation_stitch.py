"""Offline unit tests (and optional real-ffmpeg test) for video-generation stitch script."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
STITCH_SCRIPT = REPO_ROOT / "skills" / "public" / "video-generation" / "scripts" / "stitch.sh"


def _make_fake_ffmpeg(bin_dir: Path, log_path: Path, *, mode: str = "ok") -> Path:
    """Create a fake ffmpeg executable that logs argv and optional concat manifest."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_path = bin_dir / "ffmpeg"
    ffmpeg_path.write_text(
        f"""#!{sys.executable}
import json
import sys
from pathlib import Path

args = sys.argv[1:]
manifest_text = None
if "-f" in args and "concat" in args and "-i" in args:
    manifest_path = Path(args[args.index("-i") + 1])
    if manifest_path.is_file():
        manifest_text = manifest_path.read_text(encoding="utf-8")

Path({str(log_path)!r}).write_text(
    json.dumps({{"args": args, "manifest": manifest_text}}),
    encoding="utf-8",
)

mode = {mode!r}
out_path = Path(args[-1])
if mode == "fail":
    sys.stderr.write("simulated ffmpeg failure\\n")
    sys.exit(1)
if mode == "empty":
    out_path.write_bytes(b"")
    sys.exit(0)

out_path.write_bytes(b"STITCHED_MP4_BYTES")
""",
        encoding="utf-8",
    )
    ffmpeg_path.chmod(ffmpeg_path.stat().st_mode | stat.S_IEXEC)
    return ffmpeg_path


def _make_fake_ffprobe(
    bin_dir: Path,
    clip_specs: dict[str, dict[str, object]],
) -> Path:
    """Create a fake ffprobe returning per-clip stream/format metadata by basename."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    specs_path = bin_dir / "ffprobe_specs.json"
    specs_path.write_text(json.dumps(clip_specs), encoding="utf-8")
    ffprobe_path = bin_dir / "ffprobe"
    ffprobe_path.write_text(
        f"""#!{sys.executable}
import json
import sys
from pathlib import Path

args = sys.argv[1:]
specs = json.loads(Path({str(specs_path)!r}).read_text(encoding="utf-8"))
clip_name = Path(args[-1]).name
spec = specs.get(clip_name, specs.get("*", {{}}))

if spec.get("fail"):
    sys.stderr.write("simulated ffprobe failure\\n")
    sys.exit(1)

if "-select_streams" in args:
    stream_sel = args[args.index("-select_streams") + 1]
    if stream_sel == "v:0":
        for key in ("width", "height", "sample_aspect_ratio", "r_frame_rate", "duration"):
            val = spec.get(key)
            if val is not None:
                print(f"{{key}}={{val}}")
        sys.exit(0)
    if stream_sel == "a:0":
        if spec.get("has_audio", True):
            print("audio")
        sys.exit(0)

if "-show_entries" in args and "format=duration" in args[args.index("-show_entries") + 1]:
    fmt_dur = spec.get("format_duration")
    if fmt_dur is not None:
        print(fmt_dur)
    sys.exit(0)
""",
        encoding="utf-8",
    )
    ffprobe_path.chmod(ffprobe_path.stat().st_mode | stat.S_IEXEC)
    return ffprobe_path


def _make_fake_media_tools(
    bin_dir: Path,
    log_path: Path,
    *,
    ffmpeg_mode: str = "ok",
    clip_specs: dict[str, dict[str, object]] | None = None,
) -> None:
    _make_fake_ffmpeg(bin_dir, log_path, mode=ffmpeg_mode)
    default_specs = clip_specs or {
        "*": {
            "width": 720,
            "height": 1280,
            "r_frame_rate": "24/1",
            "duration": "5.0",
            "has_audio": True,
        }
    }
    _make_fake_ffprobe(bin_dir, default_specs)


def _env_with_bin(bin_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    return env


def _make_clips(tmp_path: Path, names: tuple[str, ...] = ("clip1.mp4", "clip2.mp4")) -> list[Path]:
    clips: list[Path] = []
    for idx, name in enumerate(names, start=1):
        clip = tmp_path / name
        clip.parent.mkdir(parents=True, exist_ok=True)
        clip.write_bytes(f"CLIP_{idx}_DATA".encode())
        clips.append(clip)
    return clips


def test_normalize_mode_decodes_heterogeneous_clips_through_concat_filter(tmp_path):
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "ffmpeg_log.json"
    _make_fake_media_tools(
        bin_dir,
        log_path,
        clip_specs={
            "scene 1.mp4": {"width": 721, "height": 1281, "r_frame_rate": "30/1", "duration": "6.0", "has_audio": True},
            "it's scene 2.mp4": {
                "width": 480,
                "height": 854,
                "r_frame_rate": "25/1",
                "duration": "N/A",
                "format_duration": "5.5",
                "has_audio": False,
            },
            "scene_3.mp4": {"width": 1080, "height": 1920, "r_frame_rate": "24/1", "duration": "4.0", "has_audio": True},
        },
    )

    clips = _make_clips(tmp_path, ("scene 1.mp4", "it's scene 2.mp4", "sub/scene_3.mp4"))
    out_file = tmp_path / "nested" / "outputs" / "final_ad.mp4"

    result = subprocess.run(
        [
            "bash",
            str(STITCH_SCRIPT),
            "--output-file",
            str(out_file),
            "--inputs",
            str(clips[0]),
            str(clips[1]),
            "sub/scene_3.mp4",
            "--fps",
            "24",
        ],
        cwd=tmp_path,
        env=_env_with_bin(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Stitched 3 clips successfully" in result.stdout
    assert out_file.read_bytes() == b"STITCHED_MP4_BYTES"

    # Temporary directory next to output must be cleaned up.
    leftovers = [p for p in out_file.parent.iterdir() if p.name.startswith(".stitch-tmp.")]
    assert leftovers == []

    recorded = json.loads(log_path.read_text(encoding="utf-8"))
    args = recorded["args"]
    # Normalize mode must decode separate inputs via the concat filter, never the concat demuxer.
    assert "concat" not in args
    assert recorded["manifest"] is None
    input_args = [args[i + 1] for i, tok in enumerate(args) if tok == "-i"]
    assert input_args == [str(clips[0].resolve()), str(clips[1].resolve()), str(clips[2].resolve())]

    fg = args[args.index("-filter_complex") + 1]
    # Odd clip 0 dimensions (721x1281) must round up to even H.264 dimensions (722x1282),
    # scaling via display aspect ratio (dar) before padding and resetting SAR to 1:1.
    expected_v0 = (
        "[0:v:0]fps=24,"
        "scale=w='if(gt(dar,722/1282),722,min(722,max(2,round(1282*dar/2)*2)))':"
        "h='if(gt(dar,722/1282),min(1282,max(2,round(722/dar/2)*2)),1282)',"
        "pad=722:1282:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v0];"
    )
    assert expected_v0 in fg
    assert "[0:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[a0];" in fg
    # Silent clip 1 gets trimmed synthetic stereo silence matching format duration (5.5s).
    assert "anullsrc=channel_layout=stereo:sample_rate=48000,atrim=0:5.5,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[a1];" in fg
    assert "[2:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[a2];" in fg
    assert fg.endswith("[v0][a0][v1][a1][v2][a2]concat=n=3:v=1:a=1[outv][outa]")

    assert "-map" in args and "[outv]" in args and "[outa]" in args
    assert "-c:v" in args and "libx264" in args
    assert "-c:a" in args and "aac" in args
    assert "-movflags" in args and "+faststart" in args


def test_normalize_mode_handles_all_silent_clips_without_audio_track(tmp_path):
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "ffmpeg_log.json"
    _make_fake_media_tools(
        bin_dir,
        log_path,
        clip_specs={
            "*": {"width": 1280, "height": 720, "r_frame_rate": "24/1", "duration": "4.0", "has_audio": False},
        },
    )
    clips = _make_clips(tmp_path)
    out_file = tmp_path / "silent_stitched.mp4"

    result = subprocess.run(
        [
            "bash",
            str(STITCH_SCRIPT),
            "--output-file",
            str(out_file),
            "--inputs",
            str(clips[0]),
            str(clips[1]),
        ],
        env=_env_with_bin(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    recorded = json.loads(log_path.read_text(encoding="utf-8"))
    args = recorded["args"]
    fg = args[args.index("-filter_complex") + 1]
    assert "fps=24/1" in fg
    assert "anullsrc" not in fg
    assert fg.endswith("[v0][v1]concat=n=2:v=1:a=0[outv]")
    assert "-an" in args
    assert "aac" not in args


@pytest.mark.parametrize(
    ("clip0_spec", "clip1_spec", "expected_w", "expected_h"),
    [
        # Square-pixel 16:9 canvas with anamorphic 720x576 (SAR 64:45 -> 16:9 DAR) second clip.
        (
            {"width": 1280, "height": 720, "sample_aspect_ratio": "1:1", "r_frame_rate": "24/1", "duration": "4.0", "has_audio": False},
            {"width": 720, "height": 576, "sample_aspect_ratio": "64:45", "r_frame_rate": "25/1", "duration": "4.0", "has_audio": False},
            1280,
            720,
        ),
        # Anamorphic clip 0 (720x576, SAR 64:45) derives square-pixel 16:9 target canvas 1024x576.
        (
            {"width": 720, "height": 576, "sample_aspect_ratio": "64:45", "r_frame_rate": "25/1", "duration": "4.0", "has_audio": False},
            {"width": 1280, "height": 720, "sample_aspect_ratio": "1:1", "r_frame_rate": "24/1", "duration": "4.0", "has_audio": False},
            1024,
            576,
        ),
        # Narrow-pixel anamorphic clip 0 (720x480, SAR 8:9 -> 4:3 DAR) derives square-pixel 720x540 canvas.
        (
            {"width": 720, "height": 480, "sample_aspect_ratio": "8:9", "r_frame_rate": "30/1", "duration": "4.0", "has_audio": False},
            {"width": 640, "height": 480, "sample_aspect_ratio": "1:1", "r_frame_rate": "30/1", "duration": "4.0", "has_audio": False},
            720,
            540,
        ),
    ],
    ids=["anamorphic-second-clip", "anamorphic-wide-sar-first-clip", "anamorphic-narrow-sar-first-clip"],
)
def test_normalize_mode_preserves_anamorphic_display_geometry(tmp_path, clip0_spec, clip1_spec, expected_w, expected_h):
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "ffmpeg_log.json"
    _make_fake_media_tools(
        bin_dir,
        log_path,
        clip_specs={"clip1.mp4": clip0_spec, "clip2.mp4": clip1_spec},
    )
    clips = _make_clips(tmp_path)
    out_file = tmp_path / "anamorphic_stitched.mp4"

    result = subprocess.run(
        [
            "bash",
            str(STITCH_SCRIPT),
            "--output-file",
            str(out_file),
            "--inputs",
            str(clips[0]),
            str(clips[1]),
        ],
        env=_env_with_bin(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    recorded = json.loads(log_path.read_text(encoding="utf-8"))
    fg = recorded["args"][recorded["args"].index("-filter_complex") + 1]
    assert f"scale=w='if(gt(dar,{expected_w}/{expected_h}),{expected_w},min({expected_w},max(2,round({expected_h}*dar/2)*2)))':" in fg
    assert f"h='if(gt(dar,{expected_w}/{expected_h}),min({expected_h},max(2,round({expected_w}/dar/2)*2)),{expected_h})'" in fg
    assert f"pad={expected_w}:{expected_h}:(ow-iw)/2:(oh-ih)/2,setsar=1" in fg
    assert "force_original_aspect_ratio" not in fg


def test_copy_mode_uses_concat_demuxer_escapes_quotes_and_skips_ffprobe(tmp_path):
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "ffmpeg_log.json"
    # Intentionally install only fake ffmpeg (no ffprobe) to prove copy mode does not require ffprobe.
    _make_fake_ffmpeg(bin_dir, log_path)
    for tool in ("tr", "dirname", "basename", "mkdir", "mktemp", "rm", "rmdir", "mv"):
        resolved = shutil.which(tool)
        if resolved:
            os.symlink(resolved, bin_dir / tool)

    clips = _make_clips(tmp_path, ("scene 1.mp4", "it's scene 2.mp4"))
    out_file = tmp_path / "deliverable.MOV"

    result = subprocess.run(
        [
            shutil.which("bash") or "/bin/bash",
            str(STITCH_SCRIPT),
            "--output-file",
            str(out_file),
            "--inputs",
            str(clips[0]),
            str(clips[1]),
            "--mode",
            "copy",
        ],
        env={"PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert out_file.read_bytes() == b"STITCHED_MP4_BYTES"
    recorded = json.loads(log_path.read_text(encoding="utf-8"))
    args = recorded["args"]
    assert "-f" in args and "concat" in args
    assert "-c" in args and "copy" in args
    assert "libx264" not in args
    assert "aac" not in args
    assert args[-1].endswith(".mov")

    manifest_lines = recorded["manifest"].splitlines()
    assert manifest_lines[0] == f"file '{clips[0].resolve()}'"
    escaped_second = str(clips[1].resolve()).replace("'", "'\\''")
    assert manifest_lines[1] == f"file '{escaped_second}'"


def test_in_place_output_matching_input_swaps_atomically(tmp_path):
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "ffmpeg_log.json"
    _make_fake_media_tools(bin_dir, log_path)
    clips = _make_clips(tmp_path)

    result = subprocess.run(
        [
            "bash",
            str(STITCH_SCRIPT),
            "--output-file",
            str(clips[0]),
            "--inputs",
            str(clips[0]),
            str(clips[1]),
        ],
        env=_env_with_bin(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert clips[0].read_bytes() == b"STITCHED_MP4_BYTES"


@pytest.mark.parametrize("ffmpeg_mode", ["fail", "empty"])
def test_ffmpeg_failure_or_empty_output_preserves_existing_file(tmp_path, ffmpeg_mode):
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "ffmpeg_log.json"
    _make_fake_media_tools(bin_dir, log_path, ffmpeg_mode=ffmpeg_mode)
    clips = _make_clips(tmp_path)
    out_file = tmp_path / "existing.mp4"
    out_file.write_bytes(b"ORIGINAL_VIDEO")

    result = subprocess.run(
        [
            "bash",
            str(STITCH_SCRIPT),
            "--output-file",
            str(out_file),
            "--inputs",
            str(clips[0]),
            str(clips[1]),
        ],
        env=_env_with_bin(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert out_file.read_bytes() == b"ORIGINAL_VIDEO"
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".stitch-tmp.")]
    assert leftovers == []


@pytest.mark.parametrize(
    ("extra_args", "error_fragment"),
    [
        (["--mode", "invalid"], "unsupported --mode"),
        (["--mode", "copy", "--fps", "24"], "--fps is only supported with --mode normalize"),
        (["--fps", "0"], "--fps must be an integer between 1 and 120"),
        (["--fps", "121"], "--fps must be an integer between 1 and 120"),
        (["--fps", "abc"], "--fps must be an integer between 1 and 120"),
    ],
)
def test_rejects_invalid_options_before_creating_output_dir(tmp_path, extra_args, error_fragment):
    bin_dir = tmp_path / "bin"
    _make_fake_media_tools(bin_dir, tmp_path / "log.json")
    clips = _make_clips(tmp_path)
    out_dir = tmp_path / "never-created"
    out_file = out_dir / "out.mp4"

    result = subprocess.run(
        [
            "bash",
            str(STITCH_SCRIPT),
            "--output-file",
            str(out_file),
            "--inputs",
            str(clips[0]),
            str(clips[1]),
            *extra_args,
        ],
        env=_env_with_bin(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert error_fragment in result.stderr
    assert not out_dir.exists()


def test_rejects_bad_inputs_extensions_and_probe_errors_before_touching_output(tmp_path):
    bin_dir = tmp_path / "bin"
    _make_fake_media_tools(
        bin_dir,
        tmp_path / "log.json",
        clip_specs={
            "clip1.mp4": {"width": 720, "height": 1280, "r_frame_rate": "24/1", "duration": "5.0", "has_audio": True},
            "clip2.mp4": {"width": 720, "height": 1280, "r_frame_rate": "24/1", "duration": "5.0", "has_audio": True},
            "no_video.mp4": {"has_audio": True},
            "silent_no_dur.mp4": {"width": 720, "height": 1280, "r_frame_rate": "24/1", "duration": "N/A", "has_audio": False},
        },
    )
    clips = _make_clips(tmp_path, ("clip1.mp4", "clip2.mp4", "no_video.mp4", "silent_no_dur.mp4"))
    empty_clip = tmp_path / "empty.mp4"
    empty_clip.write_bytes(b"")
    out_dir = tmp_path / "untouched"

    cases = [
        (["--output-file", str(out_dir / "out.mp4"), "--inputs", str(clips[0])], "at least 2 video clips"),
        (["--output-file", str(out_dir / "out.webm"), "--inputs", str(clips[0]), str(clips[1])], "unsupported output extension"),
        (["--output-file", str(out_dir / "out.mp4"), "--inputs", str(clips[0]), str(tmp_path / "missing.mp4")], "input clip not found"),
        (["--output-file", str(out_dir / "out.mp4"), "--inputs", str(clips[0]), str(empty_clip)], "input clip is empty"),
        (["--output-file", str(tmp_path), "--inputs", str(clips[0]), str(clips[1])], "existing directory"),
        (["--output-file", str(out_dir / "out.mp4"), "--inputs", str(clips[0]), str(clips[2])], "no valid video stream dimensions"),
        (["--output-file", str(out_dir / "out.mp4"), "--inputs", str(clips[0]), str(clips[3])], "could not determine duration of silent clip"),
    ]
    for argv, expected_err in cases:
        result = subprocess.run(
            ["bash", str(STITCH_SCRIPT), *argv],
            env=_env_with_bin(bin_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1
        assert expected_err in result.stderr
        assert not out_dir.exists()


@pytest.mark.parametrize(
    ("include_ffmpeg", "expected_err"),
    [
        (False, "ffmpeg is required"),
        (True, "ffprobe is required"),
    ],
    ids=["missing-ffmpeg", "missing-ffprobe"],
)
def test_reports_missing_media_tools_cleanly_without_creating_output_dir(tmp_path, include_ffmpeg, expected_err):
    clips = _make_clips(tmp_path)
    out_dir = tmp_path / "missing-tool-out"

    minimal_bin = tmp_path / "minimal_bin"
    minimal_bin.mkdir()
    for tool in ("tr", "dirname", "basename", "mkdir", "mktemp", "rm", "rmdir", "mv"):
        resolved = shutil.which(tool)
        if resolved:
            os.symlink(resolved, minimal_bin / tool)
    if include_ffmpeg:
        _make_fake_ffmpeg(minimal_bin, tmp_path / "log.json")

    bash_exe = shutil.which("bash") or "/bin/bash"
    result = subprocess.run(
        [
            bash_exe,
            str(STITCH_SCRIPT),
            "--output-file",
            str(out_dir / "out.mp4"),
            "--inputs",
            str(clips[0]),
            str(clips[1]),
        ],
        env={"PATH": str(minimal_bin)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert expected_err in result.stderr
    assert not out_dir.exists()


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="Real ffmpeg and ffprobe are not installed in this environment",
)
def test_real_ffmpeg_normalizes_heterogeneous_clips_end_to_end(tmp_path):
    """Verify real ffmpeg stitches heterogeneous clips including an anamorphic SAR input."""
    clip_a = tmp_path / "clip_a.mp4"
    clip_b = tmp_path / "clip_b.mov"
    clip_c = tmp_path / "clip_c_anamorphic.mp4"
    stitched = tmp_path / "stitched.mp4"

    # Clip A: 320x180 (16:9, SAR 1:1), 24fps, H.264 + 44.1kHz mono audio, 1s.
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x180:r=24:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ac",
            "1",
            str(clip_a),
        ],
        check=True,
        capture_output=True,
    )
    # Clip B: 180x240 (portrait 3:4), 30fps, MPEG-4 video-only (no audio stream), 1s.
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=180x240:r=30:d=1",
            "-c:v",
            "mpeg4",
            "-an",
            str(clip_b),
        ],
        check=True,
        capture_output=True,
    )
    # Clip C: 180x144 (coded 5:4) with SAR 64:45 -> 16:9 DAR (same geometry as PAL 720x576 64:45), 25fps, 1s.
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=lime:s=180x144:r=25:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=660:sample_rate=48000:duration=1",
            "-vf",
            "setsar=64/45",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ac",
            "2",
            str(clip_c),
        ],
        check=True,
        capture_output=True,
    )

    result = subprocess.run(
        [
            "bash",
            str(STITCH_SCRIPT),
            "--output-file",
            str(stitched),
            "--inputs",
            str(clip_a),
            str(clip_b),
            str(clip_c),
            "--fps",
            "24",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert stitched.is_file() and stitched.stat().st_size > 0

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-show_entries",
            "stream=codec_type,width,height,sample_aspect_ratio",
            "-of",
            "json",
            str(stitched),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    info = json.loads(probe.stdout)
    streams = info["streams"]
    assert {s["codec_type"] for s in streams} == {"video", "audio"}
    video_stream = next(s for s in streams if s["codec_type"] == "video")
    assert (video_stream["width"], video_stream["height"]) == (320, 180)
    assert video_stream.get("sample_aspect_ratio") == "1:1"
    duration = float(info["format"]["duration"])
    assert 2.7 <= duration <= 3.3

    # Verify the anamorphic 16:9 lime clip fills the full 320x180 width rather than
    # being squeezed to 5:4 (which would leave ~48px black pillarboxes on left/right).
    frame = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(stitched),
            "-ss",
            "2.5",
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        check=True,
        capture_output=True,
    ).stdout
    assert len(frame) == 320 * 180 * 3
    for x in (4, 315):
        offset = (90 * 320 + x) * 3
        r, g, b = frame[offset], frame[offset + 1], frame[offset + 2]
        assert g > 150 and r < 40 and b < 40, f"Expected full-width lime frame at x={x}, got RGB=({r}, {g}, {b})"
