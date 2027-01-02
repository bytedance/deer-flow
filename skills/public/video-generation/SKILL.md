---
name: video-generation
description: Use this skill when the user requests to generate videos, product ads, Reels/Shorts, or multi-shot short films. Supports structured prompts, reference images, preflight checks, and clip stitching.
---

# Video Generation Skill

## Overview

This skill generates high-quality videos using structured prompts and Python/shell helpers (`scripts/generate.py`, `scripts/preflight.py`, and `scripts/stitch.sh`). The workflow supports single-clip JSON prompts as well as beat-synced commercial short ads and multi-shot video assembly with optional reference images.

## Core Capabilities

- Create structured JSON prompts or beat-synced plain-text commercial ad prompts for AIGC video generation
- Validate commercial beat-synced prompts deterministically with `scripts/preflight.py` before rendering
- Support reference images as guidance or first/last frame anchors
- Generate single clips via `scripts/generate.py` and assemble multi-shot deliverables via `scripts/stitch.sh`

## Workflow

### Step 1: Understand Requirements

When a user requests video generation, identify:

- Subject/content: What should be in the image
- Style preferences: Art style, mood, color palette
- Technical specs: Aspect ratio, composition, lighting
- Reference image: Any image to guide generation
- You don't need to check the folder under `/mnt/user-data`

### Step 2: Create Structured Prompt

Generate a structured JSON file in `/mnt/user-data/workspace/` with naming pattern: `{descriptive-name}.json`

### Step 3: Create Reference Image (Optional when image-generation skill is available)

Generate reference image for the video generation.

- If only 1 image is provided, use it as the guided frame of the video

### Step 3: Execute Generation

Call the Python script:
```bash
python /mnt/skills/public/video-generation/scripts/generate.py \
  --prompt-file /mnt/user-data/workspace/prompt-file.json \
  --reference-images /path/to/ref1.jpg \
  --output-file /mnt/user-data/outputs/generated-video.mp4 \
  --aspect-ratio 16:9
```

Parameters:

- `--prompt-file`: Absolute path to prompt file (JSON or plain text, required)
- `--reference-images`: Absolute paths to reference images (optional). Images used by the provider must have a recognized filename extension: `.png`, `.jpg`, `.jpeg`, `.webp`, or `.gif` (case-insensitive). Missing or other extensions are rejected before submission. Filenames must match their contents: the script neither validates image contents nor converts bytes. Recognizing an extension does not guarantee that the selected provider accepts that format. Gemini decides from the prompt how to use each image, so say there whether it is the opening frame or a reference for a subject or style.
- `--output-file`: Absolute path to output video file (required)
- `--aspect-ratio`: Aspect ratio of the generated video for Gemini and BytePlus Agent Plan (optional, defaults to `16:9`; Gemini supports `16:9` and `9:16`; BytePlus Agent Plan supports `16:9`, `9:16`, `1:1`, `4:3`, `3:4`, `21:9`, `adaptive`).

## Specific Templates

Read the following template file only when matching the user request:

- [Commercial Short-Form Ad & Multi-Shot Workflow](templates/commercial-short-ad.md) — Use for 15–30s product ads, vertical Reels/Shorts/TikTok clips, report-to-video explainers, or multi-shot short films requiring `scripts/preflight.py` validation and `scripts/stitch.sh` clip stitching.

[!NOTE]
Do NOT read the python file, instead just call it with the parameters.

## Video Generation Example

User request: "Generate a short video clip depicting the opening scene from "The Chronicles of Narnia: The Lion, the Witch and the Wardrobe"

Step 1: Search for the opening scene of "The Chronicles of Narnia: The Lion, the Witch and the Wardrobe" online

Step 2: Create a JSON prompt file with the following content:

```json
{
  "title": "The Chronicles of Narnia - Train Station Farewell",
  "background": {
    "description": "World War II evacuation scene at a crowded London train station. Steam and smoke fill the air as children are being sent to the countryside to escape the Blitz.",
    "era": "1940s wartime Britain",
    "location": "London railway station platform"
  },
  "characters": ["Mrs. Pevensie", "Lucy Pevensie"],
  "camera": {
    "type": "Close-up two-shot",
    "movement": "Static with subtle handheld movement",
    "angle": "Profile view, intimate framing",
    "focus": "Both faces in focus, background soft bokeh"
  },
  "dialogue": [
    {
      "character": "Mrs. Pevensie",
      "text": "You must be brave for me, darling. I'll come for you... I promise."
    },
    {
      "character": "Lucy Pevensie",
      "text": "I will be, mother. I promise."
    }
  ],
  "audio": [
    {
      "type": "Train whistle blows (signaling departure)",
      "volume": 1
    },
    {
      "type": "Strings swell emotionally, then fade",
      "volume": 0.5
    },
    {
      "type": "Ambient sound of the train station",
      "volume": 0.5
    }
  ]
}
```

Step 3: Use the image-generation skill to generate the reference image

Load the image-generation skill and generate a single reference image `narnia-farewell-scene-01.jpg` according to the skill.

Step 4: Use the generate.py script to generate the video

With Gemini, set the aspect ratio on the command line.

```bash
python /mnt/skills/public/video-generation/scripts/generate.py \
  --prompt-file /mnt/user-data/workspace/narnia-farewell-scene.json \
  --reference-images /mnt/user-data/outputs/narnia-farewell-scene-01.jpg \
  --output-file /mnt/user-data/outputs/narnia-farewell-scene-01.mp4 \
  --aspect-ratio 16:9
```

With MiniMax, set resolution and duration on the same command that runs the script.

```bash
VIDEO_GENERATION_PROVIDER=minimax MINIMAX_VIDEO_RESOLUTION=1080P MINIMAX_VIDEO_DURATION=6 \
  python /mnt/skills/public/video-generation/scripts/generate.py \
  --prompt-file /mnt/user-data/workspace/narnia-farewell-scene.json \
  --reference-images /mnt/user-data/outputs/narnia-farewell-scene-01.jpg \
  --output-file /mnt/user-data/outputs/narnia-farewell-scene-01.mp4
```

With BytePlus Agent Plan (Seedance 2.5), one API key powers LLM planning, Seedream reference images, and video generation with native synchronized audio:

```bash
VIDEO_GENERATION_PROVIDER=byteplus_agentplan BYTEPLUS_AGENTPLAN_VIDEO_RESOLUTION=720p BYTEPLUS_AGENTPLAN_VIDEO_DURATION=6 \
  python /mnt/skills/public/video-generation/scripts/generate.py \
  --prompt-file /mnt/user-data/workspace/narnia-farewell-scene.json \
  --reference-images /mnt/user-data/outputs/narnia-farewell-scene-01.jpg \
  --output-file /mnt/user-data/outputs/narnia-farewell-scene-01.mp4 \
  --aspect-ratio 16:9
```

> Do NOT read the python file, just call it with the parameters.

## Output Handling

The generation command exits with status 1 and writes errors to stderr when
generation fails, including missing provider credentials. Likewise,
`scripts/preflight.py` exits with status 1 in `block` mode on prompt errors, and
`scripts/stitch.sh` exits with status 1 (preserving any existing output file) if
inputs are invalid or `ffmpeg` fails. Only present a video after the command
succeeds; a file left by an earlier run is not a new result.

After generation:

- Videos are typically saved in `/mnt/user-data/outputs/`
- Share generated videos (come first) with user as well as generated image if applicable, using `present_files` tool
- Provide brief description of the generation result
- Offer to iterate if adjustments needed

## Notes

- Always use English for prompts regardless of user's language
- JSON format ensures structured, parsable prompts
- Reference image enhance generation quality significantly
- Iterative refinement is normal for optimal results

## Providers (Gemini / MiniMax / BytePlus Agent Plan)

Provider credentials are read from the runtime environment, not embedded in the
script. Do not put their values in prompt files or command-line arguments.

Auto-selected by environment variables (CLI unchanged):

- `GEMINI_API_KEY` set → Gemini Omni (default; `gemini-omni-1.2-flash` through `/v1beta/interactions`, async poll).
- Otherwise, `MINIMAX_API_KEY` set → MiniMax video (`/v1/video_generation`, async 3-step poll/download).
- Otherwise, `BYTEPLUS_AGENTPLAN_API_KEY` set → BytePlus Agent Plan Seedance 2.5 (`/api/plan/v3/contents/generations/tasks`, async poll/download).
- Force with `VIDEO_GENERATION_PROVIDER=gemini|minimax|byteplus_agentplan` (aliases `byteplus`, `byteplus-agentplan`, and `seedance` are also accepted).

BytePlus Agent Plan settings:

- `BYTEPLUS_AGENTPLAN_API_KEY` (required; subscribe or upgrade at https://console.byteplus.com/ark/region:ap-southeast-1/subscription/agent-plan?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow — Seedance 2.5 video generation is included in **Large**, **Max**, and **Enterprise Shared Package** tiers).
- `BYTEPLUS_AGENTPLAN_BASE_URL` (default `https://ark.ap-southeast.bytepluses.com/api/plan/v3`).
- `BYTEPLUS_AGENTPLAN_VIDEO_MODEL` (default `dreamina-seedance-2.5`; set `dreamina-seedance-2.5-flash` for faster/lower-AFP drafts).
- `BYTEPLUS_AGENTPLAN_VIDEO_RESOLUTION` (optional, e.g. `480p`, `720p`, `1080p`).
- `BYTEPLUS_AGENTPLAN_VIDEO_DURATION` (optional integer seconds `4`–`30`, or `-1` for auto).
- `BYTEPLUS_AGENTPLAN_GENERATE_AUDIO` (optional boolean, default `true` for native synchronized audio).
- `BYTEPLUS_AGENTPLAN_VIDEO_DOWNLOAD_HOSTS` (optional comma-separated list of additional exact HTTPS download hostnames approved by the operator; BytePlus Ark TOS storage endpoints under `tos-ap-southeast-1.volces.com`, `tos-ap-southeast-1.bytepluses.com`, and `tos-cn-beijing.volces.com` are trusted by default).
- Reference images passed via `--reference-images` are all sent as `role: "reference_image"` data URLs to preserve subject/product consistency.
- For a fast draft-to-final workflow, render a `480p` preview with `dreamina-seedance-2.5-flash` first, verify framing and motion, then render the final `720p` or `1080p` clip with `dreamina-seedance-2.5`.

MiniMax uses `MINIMAX_API_HOST` (default `https://api.minimaxi.com`) and
`MINIMAX_VIDEO_MODEL` (default `MiniMax-Hailuo-2.3`). It uses the first reference
image as `first_frame_image`.

The skill downloads video files from allowlisted HTTPS hosts on port 443.
MiniMax deployments using additional storage hosts can set
`MINIMAX_VIDEO_DOWNLOAD_HOSTS` to a comma-separated list of exact hostnames
approved by the operator. Configure these names in the deployment environment.
If one custom host serves both the MiniMax API and video files, set
`MINIMAX_API_HOST` to its URL and include its hostname in
`MINIMAX_VIDEO_DOWNLOAD_HOSTS`. Every redirect must also use an approved host.

Set `MINIMAX_VIDEO_RESOLUTION` and `MINIMAX_VIDEO_DURATION` (integer seconds) to
override the API defaults. With Hailuo 2.3, use `768P` at 6 or 10 seconds, or
`1080P` at 6 seconds. For a draft and final pass, start at `768P` and switch to
`1080P` for the final 6-second clip.
