#!/usr/bin/env bash
# Concatenate two or more generated video clips into one deliverable MP4/MOV via ffmpeg.
#
# Usage:
#   bash stitch.sh \
#     --output-file /mnt/user-data/outputs/final-ad.mp4 \
#     --inputs /mnt/user-data/outputs/clip-1.mp4 /mnt/user-data/outputs/clip-2.mp4 [...] \
#     [--mode normalize|copy] \
#     [--fps 24]

set -euo pipefail

usage() {
  cat <<'EOF'
Usage: stitch.sh --output-file <path.(mp4|mov)> --inputs <clip1> <clip2> [clip3 ...] [--mode normalize|copy] [--fps <int>]

Options:
  --output-file  Destination video path (.mp4 or .mov). Written atomically; existing output is preserved on failure.
  --inputs       Two or more input video clip files in playback order.
  --mode         normalize (default, decodes separate inputs and normalizes video/audio via the concat filter)
                 or copy (lossless concat demuxer stream copy for clips with identical streams).
  --fps          Optional constant frame rate integer (1-120), supported only in normalize mode.
  -h, --help     Show this help message.
EOF
}

OUTPUT_FILE=""
MODE="normalize"
FPS=""
INPUTS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output-file)
      if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
        echo "Error: --output-file requires a file path" >&2
        exit 1
      fi
      OUTPUT_FILE="$2"
      shift 2
      ;;
    --mode)
      if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
        echo "Error: --mode requires 'normalize' or 'copy'" >&2
        exit 1
      fi
      MODE="$2"
      shift 2
      ;;
    --fps)
      if [[ $# -lt 2 || -z "$2" || "$2" == --* ]]; then
        echo "Error: --fps requires a positive integer" >&2
        exit 1
      fi
      FPS="$2"
      shift 2
      ;;
    --inputs)
      shift
      while [[ $# -gt 0 && "$1" != --* ]]; do
        INPUTS+=("$1")
        shift
      done
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

if [[ -z "$OUTPUT_FILE" ]]; then
  echo "Error: --output-file is required" >&2
  exit 1
fi

if [[ "$OUTPUT_FILE" == *$'\n'* || "$OUTPUT_FILE" == *$'\r'* ]]; then
  echo "Error: --output-file path must not contain newline characters" >&2
  exit 1
fi

if [[ -d "$OUTPUT_FILE" ]]; then
  echo "Error: --output-file points to an existing directory: $OUTPUT_FILE" >&2
  exit 1
fi

case "$MODE" in
  normalize|copy) ;;
  *)
    echo "Error: unsupported --mode '$MODE' (expected 'normalize' or 'copy')" >&2
    exit 1
    ;;
esac

if [[ -n "$FPS" ]]; then
  if [[ "$MODE" != "normalize" ]]; then
    echo "Error: --fps is only supported with --mode normalize" >&2
    exit 1
  fi
  if [[ ! "$FPS" =~ ^[1-9][0-9]*$ ]] || (( FPS > 120 )); then
    echo "Error: --fps must be an integer between 1 and 120, got '$FPS'" >&2
    exit 1
  fi
fi

if [[ "${#INPUTS[@]}" -lt 2 ]]; then
  echo "Error: --inputs requires at least 2 video clips, got ${#INPUTS[@]}" >&2
  exit 1
fi

OUT_LOWER="$(printf '%s' "$OUTPUT_FILE" | tr '[:upper:]' '[:lower:]')"
case "$OUT_LOWER" in
  *.mp4) OUT_EXT="mp4" ;;
  *.mov) OUT_EXT="mov" ;;
  *)
    echo "Error: unsupported output extension for '$OUTPUT_FILE' (supported: .mp4, .mov)" >&2
    exit 1
    ;;
esac

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "Error: ffmpeg is required for multi-shot video stitching but was not found on PATH" >&2
  exit 1
fi

if [[ "$MODE" == "normalize" ]] && ! command -v ffprobe >/dev/null 2>&1; then
  echo "Error: ffprobe is required for normalize mode stitching but was not found on PATH" >&2
  exit 1
fi

resolve_abs_path() {
  local target="$1"
  local dir
  dir="$(cd "$(dirname "$target")" && pwd -P)"
  printf '%s/%s\n' "$dir" "$(basename "$target")"
}

escape_concat_path() {
  local remaining="$1"
  local quote="'"
  local out=""
  while [[ "$remaining" == *"$quote"* ]]; do
    out+="${remaining%%"$quote"*}'\\''"
    remaining="${remaining#*"$quote"}"
  done
  printf '%s%s' "$out" "$remaining"
}

is_positive_number() {
  local val="$1"
  [[ "$val" =~ ^[0-9]+(\.[0-9]+)?$ ]] && [[ "$val" =~ [1-9] ]]
}

ABS_INPUTS=()
for clip in "${INPUTS[@]}"; do
  if [[ "$clip" == *$'\n'* || "$clip" == *$'\r'* ]]; then
    echo "Error: input clip path must not contain newline characters" >&2
    exit 1
  fi
  if [[ ! -f "$clip" ]]; then
    echo "Error: input clip not found: $clip" >&2
    exit 1
  fi
  if [[ ! -s "$clip" ]]; then
    echo "Error: input clip is empty: $clip" >&2
    exit 1
  fi
  ABS_INPUTS+=("$(resolve_abs_path "$clip")")
done

TARGET_W=""
TARGET_H=""
TARGET_FPS="$FPS"
ANY_AUDIO=0
CLIP_HAS_AUDIO=()
CLIP_DURATIONS=()

if [[ "$MODE" == "normalize" ]]; then
  for idx in "${!ABS_INPUTS[@]}"; do
    abs_clip="${ABS_INPUTS[$idx]}"
    if ! video_probe="$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height,sample_aspect_ratio,r_frame_rate,duration -of default=noprint_wrappers=1 "$abs_clip")"; then
      echo "Error: ffprobe failed to inspect video stream of '$abs_clip'" >&2
      exit 1
    fi

    clip_w=""
    clip_h=""
    clip_sar=""
    clip_fps=""
    clip_dur=""
    while IFS='=' read -r key val; do
      val="${val%$'\r'}"
      case "$key" in
        width) clip_w="$val" ;;
        height) clip_h="$val" ;;
        sample_aspect_ratio) clip_sar="$val" ;;
        r_frame_rate) clip_fps="$val" ;;
        duration) clip_dur="$val" ;;
      esac
    done <<< "$video_probe"

    if [[ ! "$clip_w" =~ ^[1-9][0-9]*$ || ! "$clip_h" =~ ^[1-9][0-9]*$ ]]; then
      echo "Error: input clip has no valid video stream dimensions: $abs_clip" >&2
      exit 1
    fi

    if [[ "$idx" -eq 0 ]]; then
      disp_w="$clip_w"
      disp_h="$clip_h"
      if [[ "$clip_sar" =~ ^[1-9][0-9]*:[1-9][0-9]*$ ]]; then
        sar_num="${clip_sar%%:*}"
        sar_den="${clip_sar##*:}"
        if (( sar_num > sar_den )); then
          disp_w=$(( (clip_w * sar_num + sar_den / 2) / sar_den ))
        elif (( sar_num < sar_den )); then
          disp_h=$(( (clip_h * sar_den + sar_num / 2) / sar_num ))
        fi
      fi
      TARGET_W=$(( disp_w + (disp_w % 2) ))
      TARGET_H=$(( disp_h + (disp_h % 2) ))
      if [[ -z "$TARGET_FPS" ]]; then
        if [[ "$clip_fps" =~ ^[1-9][0-9]*(/[1-9][0-9]*)?$ ]]; then
          TARGET_FPS="$clip_fps"
        else
          TARGET_FPS="30"
        fi
      fi
    fi

    if ! audio_probe="$(ffprobe -v error -select_streams a:0 -show_entries stream=codec_type -of default=noprint_wrappers=1:nokey=1 "$abs_clip")"; then
      echo "Error: ffprobe failed to inspect audio stream of '$abs_clip'" >&2
      exit 1
    fi
    audio_probe="${audio_probe%$'\r'}"
    if [[ -n "$audio_probe" ]]; then
      CLIP_HAS_AUDIO+=(1)
      ANY_AUDIO=1
    else
      CLIP_HAS_AUDIO+=(0)
      if ! is_positive_number "$clip_dur"; then
        if ! fmt_dur="$(ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "$abs_clip")"; then
          echo "Error: ffprobe failed to inspect duration of '$abs_clip'" >&2
          exit 1
        fi
        clip_dur="${fmt_dur%$'\r'}"
      fi
    fi
    CLIP_DURATIONS+=("$clip_dur")
  done

  if [[ "$ANY_AUDIO" -eq 1 ]]; then
    for idx in "${!ABS_INPUTS[@]}"; do
      if [[ "${CLIP_HAS_AUDIO[$idx]}" -eq 0 ]] && ! is_positive_number "${CLIP_DURATIONS[$idx]}"; then
        echo "Error: could not determine duration of silent clip for audio alignment: ${ABS_INPUTS[$idx]}" >&2
        exit 1
      fi
    done
  fi
fi

OUT_DIR="$(dirname "$OUTPUT_FILE")"
mkdir -p "$OUT_DIR"

TMP_DIR="$(mktemp -d "${OUT_DIR}/.stitch-tmp.XXXXXX")"
MANIFEST="${TMP_DIR}/concat.txt"
TMP_OUTPUT="${TMP_DIR}/output.${OUT_EXT}"

cleanup() {
  rm -f "$MANIFEST" "$TMP_OUTPUT"
  rmdir "$TMP_DIR" 2>/dev/null || true
}
trap cleanup EXIT

FFMPEG_ARGS=(
  -nostdin
  -hide_banner
  -loglevel error
  -y
)

if [[ "$MODE" == "copy" ]]; then
  : > "$MANIFEST"
  for abs_clip in "${ABS_INPUTS[@]}"; do
    escaped="$(escape_concat_path "$abs_clip")"
    printf "file '%s'\n" "$escaped" >> "$MANIFEST"
  done
  FFMPEG_ARGS+=(-f concat -safe 0 -i "$MANIFEST" -c copy)
else
  for abs_clip in "${ABS_INPUTS[@]}"; do
    FFMPEG_ARGS+=(-i "$abs_clip")
  done

  FILTER_PARTS=""
  CONCAT_INPUTS=""
  for idx in "${!ABS_INPUTS[@]}"; do
    # Scale using display aspect ratio (dar = iw*sar/ih) to square-pixel dimensions
    # before padding and resetting SAR to 1:1 so anamorphic inputs keep their displayed geometry.
    FILTER_PARTS+="[${idx}:v:0]fps=${TARGET_FPS},scale=w='if(gt(dar,${TARGET_W}/${TARGET_H}),${TARGET_W},min(${TARGET_W},max(2,round(${TARGET_H}*dar/2)*2)))':h='if(gt(dar,${TARGET_W}/${TARGET_H}),min(${TARGET_H},max(2,round(${TARGET_W}/dar/2)*2)),${TARGET_H})',pad=${TARGET_W}:${TARGET_H}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v${idx}];"
    if [[ "$ANY_AUDIO" -eq 1 ]]; then
      if [[ "${CLIP_HAS_AUDIO[$idx]}" -eq 1 ]]; then
        FILTER_PARTS+="[${idx}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[a${idx}];"
      else
        FILTER_PARTS+="anullsrc=channel_layout=stereo:sample_rate=48000,atrim=0:${CLIP_DURATIONS[$idx]},aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[a${idx}];"
      fi
      CONCAT_INPUTS+="[v${idx}][a${idx}]"
    else
      CONCAT_INPUTS+="[v${idx}]"
    fi
  done

  if [[ "$ANY_AUDIO" -eq 1 ]]; then
    FILTER_GRAPH="${FILTER_PARTS}${CONCAT_INPUTS}concat=n=${#ABS_INPUTS[@]}:v=1:a=1[outv][outa]"
    FFMPEG_ARGS+=(
      -filter_complex "$FILTER_GRAPH"
      -map "[outv]"
      -map "[outa]"
      -c:v libx264 -preset medium -crf 20 -pix_fmt yuv420p
      -c:a aac -b:a 192k -ar 48000 -ac 2
    )
  else
    FILTER_GRAPH="${FILTER_PARTS}${CONCAT_INPUTS}concat=n=${#ABS_INPUTS[@]}:v=1:a=0[outv]"
    FFMPEG_ARGS+=(
      -filter_complex "$FILTER_GRAPH"
      -map "[outv]"
      -c:v libx264 -preset medium -crf 20 -pix_fmt yuv420p
      -an
    )
  fi
fi

FFMPEG_ARGS+=(-movflags +faststart "$TMP_OUTPUT")

ffmpeg "${FFMPEG_ARGS[@]}"

if [[ ! -s "$TMP_OUTPUT" ]]; then
  echo "Error: ffmpeg completed without producing a non-empty output file" >&2
  exit 1
fi

mv -f "$TMP_OUTPUT" "$OUTPUT_FILE"
printf 'Stitched %d clips successfully to %s\n' "${#ABS_INPUTS[@]}" "$OUTPUT_FILE"
