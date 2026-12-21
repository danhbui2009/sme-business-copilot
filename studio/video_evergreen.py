"""Local V4 evergreen introduction planning renderer.

This deliberately small extension reuses the existing Windows Media Foundation
H.264 writer and Pillow typography while keeping R1 contracts and outputs intact.
It does not ingest or synthesize a person: its geometric presenter is labelled
as a planning placeholder on every scene.
"""
from __future__ import annotations

import hashlib
import argparse
import json
import re
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from . import video

PROJECT = video.PROJECT
WIDTH, HEIGHT, FPS = 1920, 1080, 30
DURATION = 60
FRAME_COUNT = 1800
GREEN = "#123A2F"
GREEN_2 = "#1F5945"
MINT = "#B9E9CF"
ACCENT = "#58B58A"
WHITE = "#FFFFFF"
CHARCOAL = "#202925"
MUTED = "#65746C"
PAPER = "#F4F7F5"
PLACEHOLDER = "PRESENTER PLACEHOLDER — OWNER FOOTAGE REQUIRED"


def word_count(text: str) -> int:
    return len(re.findall(r"\b[\w’'-]+\b", text, flags=re.UNICODE))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    return video._font(size, bold)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    return video._wrap(draw, text, font, max_width)


def _caption_chunks(text: str) -> list[str]:
    """Readable subtitle phrases: no more than two lines, 42 chars per line."""
    words = text.split()
    cues: list[str] = []
    current: list[str] = []
    for word in words:
        candidate = " ".join([*current, word])
        lines = _wrap(ImageDraw.Draw(Image.new("RGB", (1, 1))), candidate, _font(38, True), 1400)
        if current and (len(candidate) > 76 or len(lines) > 2 or any(len(line) > 42 for line in lines)):
            cues.append("\n".join(_wrap(ImageDraw.Draw(Image.new("RGB", (1, 1))), " ".join(current), _font(38, True), 1400)))
            current = [word]
        else:
            current.append(word)
    if current:
        lines = _wrap(ImageDraw.Draw(Image.new("RGB", (1, 1))), " ".join(current), _font(38, True), 1400)
        cues.append("\n".join(lines))
    if any(len(cue.splitlines()) > 2 or any(len(line) > 42 for line in cue.splitlines()) for cue in cues):
        raise ValueError("subtitle cue exceeds two lines or 42 characters per line")
    return cues


def build_subtitles(storyboard: dict[str, Any]) -> list[dict[str, Any]]:
    cues: list[dict[str, Any]] = []
    for scene in storyboard["scenes"]:
        texts = _caption_chunks(scene["narration"])
        weights = [max(1, word_count(text.replace("\n", " "))) for text in texts]
        total_weight = sum(weights)
        start = float(scene["start_seconds"])
        duration = float(scene["end_seconds"] - scene["start_seconds"])
        elapsed = 0.0
        for i, (text, weight) in enumerate(zip(texts, weights)):
            cue_start = start + elapsed
            elapsed = duration if i == len(texts) - 1 else elapsed + duration * weight / total_weight
            cue_end = start + elapsed
            cues.append({"start": round(cue_start, 3), "end": round(cue_end, 3), "text": text, "scene_id": scene["id"], "timing_status": "ESTIMATED"})
    for a, b in zip(cues, cues[1:]):
        if a["end"] > b["start"] or a["start"] >= a["end"]:
            raise ValueError("subtitle cues must be ordered, positive, and non-overlapping")
    return cues


def _srt_timestamp(seconds: float) -> str:
    ms = round(seconds * 1000)
    hours, ms = divmod(ms, 3_600_000)
    minutes, ms = divmod(ms, 60_000)
    seconds_int, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds_int:02d},{ms:03d}"


def serialize_srt(cues: list[dict[str, Any]]) -> str:
    blocks = []
    for idx, cue in enumerate(cues, 1):
        blocks.append(f"{idx}\n{_srt_timestamp(cue['start'])} --> {_srt_timestamp(cue['end'])}\n{cue['text']}")
    return "\n\n".join(blocks) + "\n"


def load_storyboard(path: Path | None = None) -> dict[str, Any]:
    path = path or PROJECT / "storyboard" / "storyboard-v4.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    validate_storyboard(data)
    return data


def validate_storyboard(data: dict[str, Any]) -> dict[str, Any]:
    duration = data.get("duration_seconds")
    if data.get("schema_version") != 1 or not isinstance(duration, (int, float)) or duration <= 0 or data.get("frame_rate") != FPS:
        raise ValueError("V4 storyboard must be schema 1 with a positive duration and 30 FPS")
    expected_frames = round(duration * FPS)
    if data.get("frame_count", expected_frames) != expected_frames or abs(expected_frames / FPS - duration) > 1e-8:
        raise ValueError("storyboard duration must resolve to an exact whole frame count")
    scenes = data.get("scenes")
    if not isinstance(scenes, list) or len(scenes) != 8:
        raise ValueError("V4 storyboard must contain exactly eight scenes")
    cursor = 0
    narration_parts: list[str] = []
    rates = []
    for scene in scenes:
        if scene.get("start_seconds") != cursor or scene.get("end_seconds", 0) <= cursor:
            raise ValueError("V4 scene boundaries must be contiguous and positive")
        if scene.get("composition_mode") not in {"TALKING_HEAD", "PRESENTER_WITH_GRAPHICS"}:
            raise ValueError(f"invalid composition mode in {scene.get('id')}")
        if scene.get("presenter_visible") is not True:
            raise ValueError("presenter area must remain visible in every scene")
        if scene.get("placeholder_label") not in {PLACEHOLDER, "Authentic Owner footage"}:
            raise ValueError("each scene must identify its presenter source")
        sentence_list = scene.get("narration_sentences")
        if not isinstance(sentence_list, list) or not sentence_list or scene.get("narration") != " ".join(sentence_list):
            raise ValueError("scene narration must preserve its sentence list exactly")
        narration_parts.extend(sentence_list)
        seconds = scene["end_seconds"] - scene["start_seconds"]
        words = word_count(scene["narration"])
        rate = words * 60 / seconds
        rates.append({"scene_id": scene["id"], "words": words, "duration_seconds": seconds, "required_wpm_without_pause": round(rate, 1)})
        if rate > 180:
            raise ValueError(f"unrealistic scene speaking rate in {scene['id']}: {rate:.1f} WPM")
        cursor = scene["end_seconds"]
    script = " ".join(narration_parts)
    if cursor != duration or script != data.get("narration_text"):
        raise ValueError("storyboard narration must equal complete approved script and total the declared duration")
    data["computed_word_count"] = word_count(script)
    data["scene_speaking_rates"] = rates
    data["overall_words_per_minute_without_pause"] = round(word_count(script) * 60 / duration, 1)
    return data


def _round_box(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], fill: str, outline: str | None = None, radius: int = 18, width: int = 2) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def _text_center(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int], text: str, size: int, color: str, bold: bool = True) -> None:
    font = _font(size, bold)
    lines = _wrap(draw, text, font, box[2] - box[0] - 28)
    if len(lines) > 2:
        raise ValueError(f"graphics label does not fit: {text}")
    rendered = "\n".join(lines)
    bbox = draw.multiline_textbbox((0, 0), rendered, font=font, spacing=4, align="center")
    h = bbox[3] - bbox[1]
    draw.multiline_text(((box[0] + box[2] - (bbox[2] - bbox[0])) / 2, (box[1] + box[3] - h) / 2), rendered, font=font, fill=color, spacing=4, align="center")


def _person_placeholder(draw: ImageDraw.ImageDraw, scene: dict[str, Any]) -> None:
    # Geometric, faceless silhouette: no portrait, likeness, avatar, or Owner claim.
    graphic = scene["composition_mode"] == "PRESENTER_WITH_GRAPHICS"
    cx = 650 if graphic else 960
    head_r = 142 if graphic else 174
    head_y = 388
    shoulders = (cx - (420 if graphic else 535), 545, cx + (420 if graphic else 535), 900)
    draw.ellipse((cx - head_r, head_y - head_r, cx + head_r, head_y + head_r), fill="#B6C0BC", outline="#87938E", width=5)
    draw.rounded_rectangle(shoulders, radius=245, fill="#53645D", outline="#405149", width=5)
    draw.rectangle((cx - 160, 500, cx + 160, 620), fill="#B6C0BC")
    # Neutral office cues remain behind the placeholder and never imply a real office.
    if graphic:
        draw.rectangle((140, 260, 360, 505), fill="#E3EAE6", outline="#D5DED9", width=4)
        draw.line((250, 260, 250, 505), fill="#D0DAD4", width=3)
        draw.line((140, 382, 360, 382), fill="#D0DAD4", width=3)
    else:
        draw.rectangle((1380, 255, 1690, 510), fill="#E3EAE6", outline="#D5DED9", width=4)
        draw.line((1535, 255, 1535, 510), fill="#D0DAD4", width=3)
        draw.line((1380, 382, 1690, 382), fill="#D0DAD4", width=3)
        draw.line((1340, 700, 1700, 700), fill="#D5DED9", width=7)


def render_scene(scene: dict[str, Any], caption: str, animation_phase: int = 0, portfolio_image: Image.Image | None = None) -> Image.Image:
    image = Image.new("RGB", (WIDTH, HEIGHT), PAPER)
    draw = ImageDraw.Draw(image)
    # Restrained natural-background placeholder, with deep-green identity trim.
    draw.rectangle((0, 0, WIDTH, 20), fill=GREEN)
    draw.rectangle((0, HEIGHT - 16, WIDTH, HEIGHT), fill=GREEN)
    draw.rectangle((74, 62, WIDTH - 74, 900), fill="#EAF0EC", outline="#D7E0DA", width=3)
    _person_placeholder(draw, scene)

    # Required exact placeholder label on every generated frame.
    _round_box(draw, (96, 82, 1038, 144), "#FFF6DF", "#D8BD71", 16, 2)
    draw.text((116, 98), PLACEHOLDER, font=_font(27, True), fill="#4D421D")

    if scene["composition_mode"] == "TALKING_HEAD":
        if scene["id"] == "scene-01-personal-introduction":
            _round_box(draw, (108, 720, 940, 842), GREEN, None, 20)
            draw.text((142, 735), "DENIS BUI", font=_font(58, True), fill=WHITE)
            draw.text((146, 802), "Business  ·  Data  ·  Technology", font=_font(29, True), fill=MINT)
        elif scene["id"] == "scene-02-professional-foundation":
            _round_box(draw, (1170, 648, 1776, 812), GREEN, None, 20)
            draw.text((1206, 670), "8+ YEARS", font=_font(43, True), fill=WHITE)
            draw.text((1206, 732), "Sales · Operations · Analysis", font=_font(24, True), fill=MINT)
        elif scene["id"] == "scene-03-core-differentiation":
            _round_box(draw, (360, 750, 1560, 832), GREEN, None, 20)
            _text_center(draw, (384, 752, 1536, 830), "Business  ·  Data  ·  Technology", 42, WHITE)
        elif scene["id"] == "scene-06-professional-values":
            values = scene["graphics"]
            _round_box(draw, (160, 760, 1760, 836), GREEN, None, 18)
            x = [195, 690, 1190]
            for label, pos in zip(values, x):
                draw.text((pos, 780), label, font=_font(29, True), fill=WHITE)
        elif scene["id"] == "scene-07-client-value":
            _round_box(draw, (280, 760, 1640, 836), GREEN, None, 18)
            _text_center(draw, (300, 760, 1620, 836), scene["graphics"][0], 40, WHITE)
        elif scene["id"] == "scene-08-personal-closing":
            _round_box(draw, (585, 742, 1335, 842), GREEN, None, 18)
            _text_center(draw, (600, 744, 1320, 840), "DENIS BUI", 54, WHITE)
    else:
        # Presenter remains the primary 58% of the composition; only supporting cards occupy the right.
        x0, x1 = 1190, 1786
        if scene["id"] == "scene-04-problem-solving":
            title = "A PRACTICAL APPROACH"
            draw.text((x0, 255), title, font=_font(28, True), fill=GREEN)
            steps = scene["graphics"]
            row_y = [330, 425, 520, 615]
            for i, (step, y) in enumerate(zip(steps, row_y)):
                active = i == min(animation_phase, len(steps) - 1)
                fill = GREEN_2 if active else WHITE
                text_color = WHITE if active else CHARCOAL
                _round_box(draw, (x0, y, x1, y + 66), fill, ACCENT if active else "#D3DDD7", 16, 3)
                draw.ellipse((x0 + 18, y + 19, x0 + 47, y + 48), fill=ACCENT if active else GREEN)
                draw.text((x0 + 68, y + 16), step, font=_font(26, True), fill=text_color)
                if i < len(steps) - 1:
                    draw.line((x0 + 32, y + 66, x0 + 32, y + 93), fill=GREEN, width=3)
        else:
            draw.text((x0, 240), "CAPABILITIES", font=_font(29, True), fill=GREEN)
            for i, label in enumerate(scene["graphics"]):
                y = 310 + i * 90
                _round_box(draw, (x0, y, x1, y + 70), WHITE, "#CAD6CF", 16, 2)
                draw.ellipse((x0 + 20, y + 23, x0 + 44, y + 47), fill=ACCENT)
                draw.text((x0 + 66, y + 15), label, font=_font(27, True), fill=CHARCOAL)
            if portfolio_image is not None:
                # Small supporting evidence only; synthetic qualifier is adjacent and legible.
                thumb = portfolio_image.convert("RGB").resize((430, 210), Image.Resampling.LANCZOS)
                image.paste(thumb, (x0 + 76, 602))
                _round_box(draw, (x0 + 65, 824, x1, 870), GREEN, None, 12)
                _text_center(draw, (x0 + 70, 824, x1 - 4, 870), "SYNTHETIC PORTFOLIO ILLUSTRATION", 18, WHITE)

    # Clear lower safe zone: captions never cover the placeholder face or nameplate.
    _round_box(draw, (116, 906, WIDTH - 116, 1020), "#FFFFFF", "#CFDAD3", 18, 2)
    lines = caption.splitlines()
    if len(lines) > 2 or any(len(line) > 42 for line in lines):
        raise ValueError(f"subtitle layout overflow: {caption}")
    cap_font = _font(37, True)
    bbox = draw.multiline_textbbox((0, 0), caption, font=cap_font, spacing=4, align="center")
    h = bbox[3] - bbox[1]
    draw.multiline_text(((WIDTH - (bbox[2] - bbox[0])) / 2, 963 - h / 2), caption, font=cap_font, fill=CHARCOAL, spacing=4, align="center")
    return image


def _locate_portfolio_image(manifest_path: Path | None = None) -> tuple[Image.Image | None, dict[str, Any] | None]:
    path = manifest_path or PROJECT / "assets" / "evergreen-asset-manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    selected = [x for x in manifest.get("assets", []) if x.get("active_for_preview") is True]
    if len(selected) > 1:
        raise ValueError("R2 planning preview supports a single optional portfolio illustration")
    if not selected:
        return None, None
    entry = selected[0]
    file_path = (PROJECT / entry["local_path"]).resolve()
    if not file_path.is_relative_to(PROJECT.resolve()) or not file_path.is_file():
        raise ValueError(f"portfolio evidence path is missing or unsafe: {entry.get('id')}")
    if sha256(file_path) != entry.get("sha256"):
        raise ValueError(f"portfolio evidence hash mismatch: {entry.get('id')}")
    with Image.open(file_path) as im:
        im.verify()
    return Image.open(file_path).convert("RGB"), entry


def render() -> dict[str, Any]:
    storyboard = load_storyboard()
    scenes_dir = PROJECT / "output" / "evergreen-scenes"
    scenes_dir.mkdir(parents=True, exist_ok=True)
    output = PROJECT / "output" / "denis-bui-evergreen-introduction-planning-preview.mp4"
    contact_path = PROJECT / "output" / "evergreen-introduction-contact-sheet.png"
    srt_path = PROJECT / "subtitles" / "denis-bui-evergreen-introduction-en.srt"
    cues = build_subtitles(storyboard)
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(serialize_srt(cues), encoding="utf-8")
    portfolio_image, selected_asset = _locate_portfolio_image()

    cue_frames: dict[tuple[str, int, int], Image.Image] = {}
    for scene in storyboard["scenes"]:
        scene_cues = [c for c in cues if c["scene_id"] == scene["id"]]
        for cue_index, cue in enumerate(scene_cues):
            phases = range(4) if scene["id"] == "scene-04-problem-solving" else range(1)
            for phase in phases:
                cue_frames[(scene["id"], cue_index, phase)] = render_scene(scene, cue["text"], phase, portfolio_image if scene["id"] == "scene-05-applied-capabilities" else None)

    # Contact sheet uses an in-scene representative subtitle card at each scene's midpoint.
    sheet_w, sheet_h, gap = 800, 450, 28
    sheet = Image.new("RGB", (2 * sheet_w + 3 * gap, 4 * (sheet_h + 55) + 5 * gap), "#E9EFEB")
    sd = ImageDraw.Draw(sheet)
    scene_stills: list[tuple[dict[str, Any], Image.Image]] = []
    for i, scene in enumerate(storyboard["scenes"]):
        scene_cues = [c for c in cues if c["scene_id"] == scene["id"]]
        mid = (scene["start_seconds"] + scene["end_seconds"]) / 2
        active = next((j for j, cue in enumerate(scene_cues) if cue["start"] <= mid < cue["end"]), 0)
        phase = min(3, int(4 * (mid - scene["start_seconds"]) / (scene["end_seconds"] - scene["start_seconds"]))) if scene["id"] == "scene-04-problem-solving" else 0
        still = cue_frames[(scene["id"], active, phase)]
        scene_stills.append((scene, still))
        x, y = gap + (i % 2) * (sheet_w + gap), gap + (i // 2) * (sheet_h + 55 + gap)
        sheet.paste(still.resize((sheet_w, sheet_h), Image.Resampling.LANCZOS), (x, y))
        sd.text((x + 4, y + sheet_h + 12), f"{scene['start_seconds']:02d}–{scene['end_seconds']:02d}s  {scene['title']}", font=_font(22, True), fill=CHARCOAL)
        reduced = still.resize((640, 360), Image.Resampling.LANCZOS)
        reduced.save(scenes_dir / f"{scene['id']}-640x360.png", format="PNG", optimize=True)
    contact_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(contact_path, format="PNG", optimize=True)
    for scene, still in scene_stills:
        still.save(scenes_dir / f"{scene['id']}.png", format="PNG", optimize=True)

    # Deterministic fixed timeline: exactly one unique scene/caption frame per temporal interval,
    # repeated as needed to exactly 1,800 frames. No added audio or fabricated speech.
    per_frame: list[Image.Image] = []
    for frame_index in range(FRAME_COUNT):
        t = frame_index / FPS
        scene = next(s for s in storyboard["scenes"] if s["start_seconds"] <= t < s["end_seconds"])
        scene_cues = [c for c in cues if c["scene_id"] == scene["id"]]
        cue_index = next((j for j, cue in enumerate(scene_cues) if cue["start"] <= t < cue["end"]), len(scene_cues) - 1)
        phase = min(3, int(4 * (t - scene["start_seconds"]) / (scene["end_seconds"] - scene["start_seconds"]))) if scene["id"] == "scene-04-problem-solving" else 0
        per_frame.append(cue_frames[(scene["id"], cue_index, phase)])

    output.unlink(missing_ok=True)
    writer = video._MediaFoundationWriter(output, False)
    try:
        for i, image in enumerate(per_frame):
            writer.write_video(image, i)
    finally:
        writer.finish()
    media = video.inspect_mp4(output)
    checks = {
        "mp4": media["container"] == "MP4", "h264": media["video_codec"] == "H.264",
        "resolution": [media["width"], media["height"]] == [WIDTH, HEIGHT],
        "fps": media["frame_rate"] == FPS, "duration": media["duration_seconds"] == 60.0,
        "frame_count": bool(media.get("tracks")) and media["tracks"][0].get("frame_count") == FRAME_COUNT,
        "silent_planning_preview": media["audio_codec"] == "NONE",
    }
    if not all(checks.values()):
        raise RuntimeError(f"R2 preview media checks failed: {checks}; media={media}")
    return {"output": str(output.relative_to(PROJECT)).replace("\\", "/"), "contact_sheet": str(contact_path.relative_to(PROJECT)).replace("\\", "/"),
            "srt": str(srt_path.relative_to(PROJECT)).replace("\\", "/"), "media": media, "checks": checks,
            "frame_count": FRAME_COUNT, "word_count": storyboard["computed_word_count"], "subtitle_cues": len(cues),
            "selected_portfolio_asset": selected_asset["id"] if selected_asset else None,
            "narration_timing_status": "ESTIMATED_ONLY; Owner recording required"}


def package_candidate() -> dict[str, Any]:
    deliverables = [
        PROJECT / "script" / "narration-v4.md", PROJECT / "storyboard" / "storyboard-v4.json",
        PROJECT / "subtitles" / "denis-bui-evergreen-introduction-en.srt", PROJECT / "input" / "README.md",
        PROJECT / "audio" / "recording-guide-v4.md", PROJECT / "output" / "denis-bui-evergreen-introduction-planning-preview.mp4",
        PROJECT / "output" / "evergreen-introduction-contact-sheet.png", PROJECT / "assets" / "evergreen-asset-manifest.json",
        PROJECT / "evidence" / "media-capability-preflight.json", PROJECT / "evidence" / "PAIPS-VIDEO-002-R2-ACCEPTANCE.json",
        PROJECT / "evidence" / "PAIPS-VIDEO-002-R2-EXECUTION.md",
    ]
    scene_files = sorted((PROJECT / "output" / "evergreen-scenes").glob("*.png"))
    deliverables.extend(scene_files)
    deliverables.append(PROJECT / "evidence" / "media-capability-preflight.html")
    missing = [str(p) for p in deliverables if not p.is_file()]
    if missing:
        raise FileNotFoundError("R2 package missing: " + ", ".join(missing))
    target = PROJECT / "output" / "PAIPS-VIDEO-002-R2-local-candidate.zip"
    entries = [{"path": str(p.relative_to(PROJECT)).replace("\\", "/"), "bytes": p.stat().st_size, "sha256": sha256(p)} for p in deliverables]
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for p in deliverables:
            archive.write(p, arcname=str(p.relative_to(PROJECT)).replace("\\", "/"))
        archive.writestr("MANIFEST.json", json.dumps({"project_id": "ai-evaluation-introduction", "refinement": "PAIPS-VIDEO-002-R2", "external_publication": "NOT_AUTHORIZED", "files": entries}, indent=2))
    return {"path": str(target.relative_to(PROJECT)).replace("\\", "/"), "bytes": target.stat().st_size, "sha256": sha256(target), "files": len(entries)}


def verify() -> dict[str, Any]:
    storyboard = load_storyboard()
    cues = build_subtitles(storyboard)
    preview = PROJECT / "output" / "denis-bui-evergreen-introduction-planning-preview.mp4"
    srt = PROJECT / "subtitles" / "denis-bui-evergreen-introduction-en.srt"
    media = video.inspect_mp4(preview) if preview.is_file() else {}
    content = " ".join(" ".join(c["text"].splitlines()) for c in cues)
    expected = " ".join(storyboard["narration_text"].split())
    script_path = PROJECT / "script" / "narration-v4.md"
    script_text = script_path.read_text(encoding="utf-8").split("---\n\n", 1)[-1].strip()
    manifest_path = PROJECT / "assets" / "evergreen-asset-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    asset_hashes_ok = True
    for asset in manifest.get("assets", []):
        local = (PROJECT / asset["local_path"]).resolve()
        source = (video.ROOT / asset["source"]).resolve()
        asset_hashes_ok = asset_hashes_ok and local.is_relative_to(PROJECT.resolve()) and local.is_file() and sha256(local) == asset.get("sha256")
        asset_hashes_ok = asset_hashes_ok and source.is_relative_to(video.ROOT.resolve()) and source.is_file() and sha256(source) == asset.get("source_sha256")
    text_files = [script_path, PROJECT / "storyboard" / "storyboard-v4.json", srt, PROJECT / "audio" / "recording-guide-v4.md", PROJECT / "input" / "README.md", manifest_path]
    text_blob = "\n".join(p.read_text(encoding="utf-8") for p in text_files if p.is_file())
    privacy_ok = not re.search(r"(?i)(?:\b[A-Z]:\\|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|\bsk-[A-Za-z0-9]{20,}|\bBearer\s+[A-Za-z0-9._-]+)", text_blob)
    checks = {
        "storyboard_8_contiguous_scenes": len(storyboard["scenes"]) == 8 and storyboard["scenes"][0]["start_seconds"] == 0 and storyboard["scenes"][-1]["end_seconds"] == 60,
        "narration_complete_in_order": " ".join(content.split()) == expected,
        "subtitle_timing_estimated": all(c["timing_status"] == "ESTIMATED" for c in cues),
        "subtitle_two_lines_max": all(len(c["text"].splitlines()) <= 2 for c in cues),
        "subtitle_ordered_nonoverlap": all(a["end"] == b["start"] for a,b in zip(cues,cues[1:])) and all(c["start"] < c["end"] for c in cues),
        "subtitle_file_present": srt.is_file(),
        "script_matches_storyboard": " ".join(script_text.split()) == expected,
        "all_eight_scene_cards": all((PROJECT/"output"/"evergreen-scenes"/f"{s['id']}.png").is_file() for s in storyboard["scenes"]),
        "all_reduced_frames": all((PROJECT/"output"/"evergreen-scenes"/f"{s['id']}-640x360.png").is_file() for s in storyboard["scenes"]),
        "contact_sheet_present": (PROJECT/"output"/"evergreen-introduction-contact-sheet.png").is_file(),
        "active_asset_source_and_snapshot_hashes": asset_hashes_ok,
        "private_contact_secret_scan": privacy_ok,
        "mp4_h264": media.get("container") == "MP4" and media.get("video_codec") == "H.264",
        "mp4_dimensions_fps": [media.get("width"),media.get("height")] == [WIDTH,HEIGHT] and media.get("frame_rate") == FPS,
        "mp4_exact_duration_and_frames": media.get("duration_seconds") == 60.0 and bool(media.get("tracks")) and media["tracks"][0].get("frame_count") == FRAME_COUNT,
        "mp4_is_silent_planning_preview": media.get("audio_codec") == "NONE",
    }
    result={"status":"CURRENT_PASS" if all(checks.values()) else "FAIL","checks":checks,"media":media,"word_count":storyboard["computed_word_count"],"overall_wpm_without_pause":storyboard["overall_words_per_minute_without_pause"],"scene_speaking_rates":storyboard["scene_speaking_rates"],"subtitle_cue_count":len(cues),"subtitle_timing":"ESTIMATED; not speech-aligned"}
    return result


def main(argv: list[str] | None = None) -> int:
    parser=argparse.ArgumentParser(description="Build or verify the local V4 evergreen planning preview.")
    sub=parser.add_subparsers(dest="command",required=True)
    sub.add_parser("build"); sub.add_parser("verify")
    sub.add_parser("media-status", help="Verify the pinned local FFmpeg/FFprobe toolchain and required capabilities")
    sub.add_parser("verify-media", help="Probe and fully decode the synthetic candidate, if present")
    synthetic_parser=sub.add_parser("test-synthetic", help="Build the deterministic synthetic audiovisual composition test")
    synthetic_parser.add_argument("--output", default="output/evergreen-media-pipeline-synthetic-test.mp4", help="New project output path; existing candidates are never overwritten")
    final_parser=sub.add_parser("build-final", help="Build from the Owner recording; never substitutes synthetic media")
    final_parser.add_argument("--output", default="output/denis-bui-evergreen-introduction-review-candidate.mp4", help="New project output path; existing candidates are never overwritten")
    final_parser.add_argument("--duration", type=float, default=75.0, help="Target presentation duration in seconds (whole 30 FPS frames)")
    final_parser.add_argument("--storyboard", default="storyboard/storyboard-v4-production.json", help="Production storyboard path")
    final_parser.add_argument("--srt", default="subtitles/denis-bui-evergreen-introduction-review-en.srt", help="Subtitle file path")
    args=parser.parse_args(argv)
    if args.command=="build":
        result=render()
    elif args.command=="verify":
        result=verify()
    else:
        from . import media
        if args.command == "media-status":
            tc=media.resolve_toolchain()
            enc=media._run(tc["ffmpeg"],["-hide_banner","-encoders"]).stdout
            dec=media._run(tc["ffmpeg"],["-hide_banner","-decoders"]).stdout
            fil=media._run(tc["ffmpeg"],["-hide_banner","-filters"]).stdout
            checks={"libx264": "libx264" in enc, "aac_encoder": "aac" in enc, "h264_decoder": "h264" in dec,
                    "aac_decoder": "aac" in dec, **{f"filter_{x}": x in fil for x in ("scale","crop","overlay","drawtext","subtitles","fps","aresample","atrim","concat","setsar")}}
            result={"status":"CURRENT_PASS" if all(checks.values()) else "FAIL","version":tc["version_output"],"checks":checks}
        elif args.command == "verify-media":
            target=PROJECT/"output"/"evergreen-media-pipeline-synthetic-test.mp4"
            result=media.verify_output(target,full_decode=True) if target.is_file() else {"status":"NOT_VERIFIED","reason":"synthetic candidate is missing"}
        elif args.command == "test-synthetic":
            target=Path(args.output)
            target=target if target.is_absolute() else PROJECT/target
            source=PROJECT/"evidence"/"r3-synthetic-source-markers.mp4"
            if target.is_file():
                result=media.verify_output(target,full_decode=True)
            else:
                if not source.is_file(): media.create_synthetic_fixture(source)
                result=media.compose(source,target,source_start=2,synthetic_test=True)
        else:
            source=PROJECT/"input"/"talking-head.mp4"
            if not source.is_file():
                result={"status":"OWNER_INPUT_MISSING","required_input":"input/talking-head.mp4","message":"Add authentic Owner footage; synthetic footage is never used for production."}
            else:
                target=Path(args.output)
                target=target if target.is_absolute() else PROJECT/target
                storyboard_path=Path(args.storyboard)
                storyboard_path=storyboard_path if storyboard_path.is_absolute() else PROJECT/storyboard_path
                srt_path=Path(args.srt)
                srt_path=srt_path if srt_path.is_absolute() else PROJECT/srt_path
                result=media.build_owner_final(source,target,duration_seconds=args.duration,storyboard_path=storyboard_path,srt_path=srt_path)
    print(json.dumps(result,indent=2,ensure_ascii=False))
    return 0 if result.get("status", "CURRENT_PASS")=="CURRENT_PASS" and all(result.get("checks",{}).values()) else (0 if args.command in {"build","build-final"} and result.get("status")=="OWNER_INPUT_MISSING" else 1)


if __name__ == "__main__":
    raise SystemExit(main())
