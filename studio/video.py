"""Small, local-only video production path for PAIPS introduction videos.

The renderer uses Pillow for deterministic 1080p scene cards and Windows Media
Foundation for H.264/AAC MP4 encoding. It has no network or external actions.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import struct
import sys
import wave
from pathlib import Path
from typing import Any
import uuid
import shutil
import zipfile

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .core import ROOT

SLUG = "ai-evaluation-introduction"
PROJECT = ROOT / "projects" / SLUG
WIDTH, HEIGHT, FPS = 1920, 1080, 30
VIDEO_CODEC = "H.264"
GREEN = "#123A2F"
GREEN_LIGHT = "#38A477"
GREEN_PALE = "#B9E9CF"
WHITE = "#FFFFFF"
CHARCOAL = "#202925"
MUTED = "#60756B"
STATUSES = {"CURRENT_PASS", "HISTORICAL_PASS", "NOT_VERIFIED", "FAIL", "DEFERRED", "NOT_APPLICABLE"}


class VideoError(ValueError):
    pass


def load_storyboard() -> dict[str, Any]:
    path = PROJECT / "storyboard" / "storyboard.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VideoError(f"Cannot read storyboard: {exc}") from exc
    validate_storyboard(data)
    return data


def validate_storyboard(data: dict[str, Any]) -> int:
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise VideoError("storyboard must be a schema_version 1 object")
    scenes = data.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        raise VideoError("storyboard.scenes must be a non-empty array")
    ids: set[str] = set()
    expected_start = 0
    for i, scene in enumerate(scenes, start=1):
        if not isinstance(scene, dict):
            raise VideoError(f"scene {i} must be an object")
        for field in ("id", "title", "narration", "visual", "asset_ids", "emphasis"):
            if field not in scene:
                raise VideoError(f"scene {i} is missing {field}")
        if scene["id"] in ids:
            raise VideoError(f"duplicate scene id: {scene['id']}")
        ids.add(scene["id"])
        start, end = scene.get("start_seconds"), scene.get("end_seconds")
        if not isinstance(start, int) or not isinstance(end, int) or start != expected_start or end <= start:
            raise VideoError(f"scene {scene['id']} must have contiguous positive integer boundaries")
        expected_start = end
        if not isinstance(scene["narration"], str) or not scene["narration"].strip():
            raise VideoError(f"scene {scene['id']} narration must be non-empty")
        if not isinstance(scene["asset_ids"], list) or not scene["asset_ids"]:
            raise VideoError(f"scene {scene['id']} must reference at least one asset")
    if data.get("resolution") != [WIDTH, HEIGHT] or data.get("frame_rate") != FPS:
        raise VideoError("storyboard output must be 1920x1080 at 30 FPS")
    if expected_start < 85 or expected_start > 100:
        raise VideoError("storyboard duration must be 85–100 seconds")
    return expected_start


def safe_project_path(relative: str | Path) -> Path:
    path = (PROJECT / relative).resolve()
    if not path.is_relative_to(PROJECT.resolve()):
        raise VideoError("output path escapes the video project")
    return path


def stage_assets() -> None:
    """Copy the project-approved, read-only source list into an immutable snapshot."""
    manifest_path = safe_project_path("assets/asset-manifest.json")
    if manifest_path.exists():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
            source_list = json.loads(safe_project_path("assets/asset-sources.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise VideoError(f"Cannot refresh asset metadata: {exc}") from exc
        metadata = {item["id"]: item for item in source_list.get("assets", [])}
        for entry in existing.get("assets", []):
            spec = metadata.get(entry.get("id"))
            if not spec:
                continue
            target = safe_project_path(entry["local_copy"])
            if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != entry.get("sha256"):
                raise VideoError(f"approved local asset snapshot changed: {entry.get('id')}")
            entry.update({key: value for key, value in spec.items() if key != "id"})
        manifest_path.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return
    source_list = safe_project_path("assets/asset-sources.json")
    try:
        data = json.loads(source_list.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VideoError(f"Cannot read approved source list: {exc}") from exc
    entries = []
    for item in data.get("assets", []):
        source = (ROOT / item["source"]).resolve()
        if not source.is_relative_to(ROOT.resolve()) or not source.is_file():
            raise VideoError(f"approved source missing or outside PAIPS: {item.get('source')}")
        target = safe_project_path(Path("assets/approved") / f"{item['id']}.png")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        entries.append({**item, "local_copy": str(target.relative_to(PROJECT)).replace("\\", "/"), "sha256": digest,
                        "size_bytes": target.stat().st_size, "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()})
    manifest = {"schema_version": 1, "project_id": "PAIPS-VIDEO-001", "owner": "Denis Bui", "purpose": "Local video composition only; no publication authorization.", "assets": entries}
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def resolve_assets() -> dict[str, dict[str, Any]]:
    manifest_path = PROJECT / "assets" / "asset-manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VideoError(f"Cannot read approved asset manifest: {exc}") from exc
    if manifest.get("schema_version") != 1 or not isinstance(manifest.get("assets"), list):
        raise VideoError("asset manifest must use schema_version 1 and include assets")
    found: dict[str, dict[str, Any]] = {}
    for item in manifest["assets"]:
        if not isinstance(item, dict) or not item.get("id") or not item.get("local_copy"):
            raise VideoError("asset entry requires id and local_copy")
        if item["id"] in found:
            raise VideoError(f"duplicate asset id: {item['id']}")
        path = safe_project_path(item["local_copy"])
        if not path.is_file():
            raise VideoError(f"missing approved asset {item['id']}: {item['local_copy']}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != item.get("sha256"):
            raise VideoError(f"approved asset hash mismatch: {item['id']}")
        try:
            with Image.open(path) as im:
                im.verify()
        except Exception as exc:
            raise VideoError(f"approved asset is not a readable image: {item['id']}") from exc
        found[item["id"]] = {**item, "path": path}
    for scene in load_storyboard()["scenes"]:
        for asset_id in scene["asset_ids"]:
            if asset_id not in found:
                raise VideoError(f"scene {scene['id']} references unknown asset: {asset_id}")
    return found


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / ("segoeuib.ttf" if bold else "segoeui.ttf"),
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / ("arialbd.ttf" if bold else "arial.ttf"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size)
            except OSError:
                pass
    return ImageFont.load_default()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and draw.textbbox((0, 0), candidate, font=font)[2] > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _fit_lines(draw: ImageDraw.ImageDraw, text: str, max_width: int, max_lines: int,
               max_size: int, min_size: int = 20, bold: bool = True) -> tuple[ImageFont.ImageFont, list[str]]:
    """Choose the largest local font that keeps text within its assigned rectangle."""
    for size in range(max_size, min_size - 1, -2):
        font = _font(size, bold)
        lines = _wrap(draw, text, font, max_width)
        if len(lines) <= max_lines and all(draw.textbbox((0, 0), line, font=font)[2] <= max_width for line in lines):
            return font, lines
    raise VideoError(f"text cannot fit in {max_lines} lines at the minimum font size: {text[:72]}")


def _fit_asset(image: Image.Image, box: tuple[int, int, int, int], radius: int = 22) -> Image.Image:
    x, y, w, h = box
    fitted = ImageOps.fit(image.convert("RGB"), (w, h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.45))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)
    fitted.putalpha(mask)
    return fitted


def render_scene(scene: dict[str, Any], assets: dict[str, dict[str, Any]], animation_step: int | None = None) -> Image.Image:
    image = Image.new("RGB", (WIDTH, HEIGHT), GREEN)
    draw = ImageDraw.Draw(image)
    # Subtle, restrained color fields. No external stock material or remote fonts.
    draw.ellipse((1450, -510, 2390, 430), fill="#194C3D")
    draw.ellipse((-550, 780, 440, 1770), fill="#174638")
    draw.rounded_rectangle((70, 66, 1850, 1008), radius=32, outline="#2C604E", width=2)
    draw.rounded_rectangle((104, 102, 390, 154), radius=18, fill=GREEN_LIGHT)
    draw.text((126, 112), "AI EVALUATION", font=_font(25, True), fill=WHITE)
    draw.text((1750, 112), f"{scene['start_seconds']:02.0f}s", font=_font(24, True), fill=GREEN_PALE)

    title_y = 205
    if scene.get("nameplate"):
        name_font = _font(33, True)
        draw.text((128, 176), scene["nameplate"], font=name_font, fill=GREEN_PALE)
        title_y = 230
    title_font, title_lines = _fit_lines(draw, scene["title"], 650, 2, 58, 44)
    for line in title_lines[:2]:
        draw.text((128, title_y), line, font=title_font, fill=WHITE)
        title_y += 68

    labels = scene.get("callouts", [])
    label_y = max(title_y + 22, 380)
    for label in labels[:3]:
        pill_height = 80
        draw.rounded_rectangle((132, label_y, 755, label_y + pill_height), radius=16, fill="#1B4638", outline="#44765F", width=2)
        draw.ellipse((151, label_y + 22, 174, label_y + 45), fill=GREEN_LIGHT)
        label_font, label_lines = _fit_lines(draw, label, 525, 2, 25, 19)
        label_text = "\n".join(label_lines)
        label_bbox = draw.multiline_textbbox((0, 0), label_text, font=label_font, spacing=2)
        label_height = label_bbox[3] - label_bbox[1]
        draw.multiline_text((194, label_y + (pill_height - label_height) / 2), label_text,
                            font=label_font, fill=WHITE, spacing=2)
        label_y += 94

    workflow_steps = scene.get("workflow_steps", [])
    if workflow_steps:
        centers = [154 + i * (570 / max(1, len(workflow_steps) - 1)) for i in range(len(workflow_steps))]
        y = 748
        for i in range(len(workflow_steps) - 1):
            draw.line((centers[i], y, centers[i + 1], y), fill="#608472", width=5)
        active = animation_step if animation_step is not None else len(workflow_steps) - 1
        for i, (cx, label) in enumerate(zip(centers, workflow_steps)):
            fill = GREEN_LIGHT if i <= active else "#193F33"
            outline = GREEN_PALE if i <= active else "#608472"
            draw.ellipse((cx - 17, y - 17, cx + 17, y + 17), fill=fill, outline=outline, width=3)
            label_font = _font(17, True)
            lines = _wrap(draw, label, label_font, 148)
            text = "\n".join(lines[:2])
            box = draw.multiline_textbbox((0, 0), text, font=label_font, spacing=2, align="center")
            draw.multiline_text((cx - (box[2] - box[0]) / 2, y + 25), text, font=label_font, fill=WHITE if i <= active else GREEN_PALE, spacing=2, align="center")

    asset = assets[scene["asset_ids"][0]]
    with Image.open(asset["path"]) as opened:
        chosen = opened.convert("RGB")
    draw.rounded_rectangle((836, 204, 1772, 788), radius=28, fill="#0B211B", outline="#4A7E66", width=3)
    card = _fit_asset(chosen, (850, 218, 908, 556), radius=18)
    image.paste(card, (850, 218), card)
    draw.rounded_rectangle((872, 806, 1738, 866), radius=16, fill="#FFFFFF")
    caption = scene.get("evidence_label", asset.get("asset_type", "Portfolio visual"))
    caption_font, caption_lines = _fit_lines(draw, caption, 800, 2, 22, 16)
    caption_text = "\n".join(caption_lines)
    caption_bbox = draw.multiline_textbbox((0, 0), caption_text, font=caption_font, spacing=0)
    caption_height = caption_bbox[3] - caption_bbox[1]
    draw.multiline_text((900, 836 - caption_height / 2), caption_text, font=caption_font,
                        fill=CHARCOAL, spacing=0)

    narration = scene["narration"].strip()
    subtitle_font, sub_lines = _fit_lines(draw, narration, 1510, 2, 34, 20)
    content = "\n".join(sub_lines)
    bbox = draw.multiline_textbbox((0, 0), content, font=subtitle_font, spacing=6, align="center")
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    subtitle_box = (145, 887, 1775, 990)
    draw.rounded_rectangle(subtitle_box, radius=22, fill="#F6FAF7")
    draw.multiline_text(((WIDTH - tw) / 2, 938 - th / 2), content, font=subtitle_font,
                        fill=CHARCOAL, spacing=6, align="center")
    draw.text((146, 1020), "SYNTHETIC DEMONSTRATION  •  HUMAN REVIEW REQUIRED", font=_font(20, True), fill=GREEN_PALE)
    draw.text((1660, 1020), "DENIS BUI", font=_font(20, True), fill=WHITE)
    return image


def build_frames() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    storyboard = load_storyboard()
    assets = resolve_assets()
    frames: list[dict[str, Any]] = []
    for scene in storyboard["scenes"]:
        preview_scene = {**scene, "narration": _caption_chunks(scene["narration"])[0][0].replace("\n", " ")}
        frame = render_scene(preview_scene, assets, 0 if scene.get("workflow_steps") else None)
        path = safe_project_path(Path("output") / "scenes" / f"{scene['id']}.png")
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.save(path, format="PNG", optimize=True)
        if frame.size != (WIDTH, HEIGHT):
            raise VideoError(f"bad scene frame size: {scene['id']}")
        extrema = frame.getextrema()
        if all(lo == hi for lo, hi in extrema):
            raise VideoError(f"blank scene frame: {scene['id']}")
        frames.append({"scene": scene, "image": frame, "path": path})
    make_contact_sheet(frames)
    return frames, assets


def make_contact_sheet(frames: list[dict[str, Any]]) -> Path:
    width, height = 800, 450
    gap, pad = 28, 28
    columns = 2
    rows = math.ceil(len(frames) / columns)
    sheet = Image.new("RGB", (columns * width + (columns + 1) * gap, rows * (height + 48) + (rows + 1) * gap), "#EEF3F0")
    draw = ImageDraw.Draw(sheet)
    for i, item in enumerate(frames):
        x = gap + (i % columns) * (width + gap)
        y = gap + (i // columns) * (height + 48 + gap)
        thumb = item["image"].resize((width, height), Image.Resampling.LANCZOS)
        sheet.paste(thumb, (x, y))
        scene = item["scene"]
        label = f"{scene['id']}  {scene['start_seconds']:02d}–{scene['end_seconds']:02d}s  {scene['title']}"
        draw.text((x + 2, y + height + 10), label, font=_font(22, True), fill=CHARCOAL)
    path = safe_project_path("output/scene-contact-sheet.png")
    path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(path, format="PNG", optimize=True)
    return path


def _caption_chunks(text: str, max_chars: int = 44) -> list[tuple[str, int]]:
    chunks: list[tuple[str, int]] = []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        words = sentence.split()
        lines: list[str] = []
        current = ""
        for word in words:
            trial = (current + " " + word).strip()
            if current and len(trial) > max_chars:
                lines.append(current)
                current = word
            else:
                current = trial
        if current:
            lines.append(current)
        for i in range(0, len(lines), 2):
            line_group = lines[i:i + 2]
            count = len(" ".join(line_group).split())
            chunks.append(("\n".join(line_group), count))
    return chunks


def make_srt(storyboard: dict[str, Any], duration: float | None = None) -> str:
    scale = (duration / storyboard["scenes"][-1]["end_seconds"]) if duration else 1.0
    chunks: list[str] = []
    index = 1
    for scene in storyboard["scenes"]:
        start = float(scene["start_seconds"]) * scale
        end = float(scene["end_seconds"]) * scale
        subtitles = _caption_chunks(scene["narration"])
        weights = [max(1, weight) for _, weight in subtitles]
        total_weight = sum(weights) or 1
        cursor = start
        for (subtitle_text, _), weight in zip(subtitles, weights):
            sentence_end = cursor + (end - start) * weight / total_weight
            chunks.extend([str(index), f"{_srt_time(cursor)} --> {_srt_time(sentence_end)}", subtitle_text, ""])
            index += 1
            cursor = sentence_end
    return "\n".join(chunks)


def _playback_frames(storyboard: dict[str, Any], assets: dict[str, dict[str, Any]], duration: float | None = None) -> list[dict[str, Any]]:
    scale = (duration / storyboard["scenes"][-1]["end_seconds"]) if duration else 1.0
    output = []
    for scene in storyboard["scenes"]:
        scene_start = float(scene["start_seconds"]) * scale
        scene_end = float(scene["end_seconds"]) * scale
        subtitles = _caption_chunks(scene["narration"])
        weights = [max(1, weight) for _, weight in subtitles]
        total = sum(weights) or 1
        cursor = scene_start
        for (subtitle, _), weight in zip(subtitles, weights):
            end = cursor + (scene_end - scene_start) * weight / total
            steps = scene.get("workflow_steps", [])
            if steps:
                segment_duration = (end - cursor) / len(steps)
                for step_index in range(len(steps)):
                    step_start = cursor + step_index * segment_duration
                    step_end = cursor + (step_index + 1) * segment_duration
                    display = {**scene, "narration": subtitle.replace("\n", " "), "start_seconds": step_start, "end_seconds": step_end}
                    output.append({"scene": display, "image": render_scene(display, assets, step_index)})
            else:
                display = {**scene, "narration": subtitle.replace("\n", " "), "start_seconds": cursor, "end_seconds": end}
                output.append({"scene": display, "image": render_scene(display, assets)})
            cursor = end
    return output


def _srt_time(value: float) -> str:
    ms = max(0, round(value * 1000))
    hours, ms = divmod(ms, 3_600_000)
    minutes, ms = divmod(ms, 60_000)
    seconds, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def _guid(value: str) -> Any:
    import ctypes
    raw = uuid.UUID(value).bytes_le
    GUID = _guid_type()
    return GUID.from_buffer_copy(raw)


def _media_foundation_frame(image: Image.Image) -> Image.Image:
    """Convert Pillow's top-down raster to the orientation expected by the MF sink writer."""
    return ImageOps.flip(image.convert("RGB"))


_GUID_TYPE = None
def _guid_type() -> Any:
    global _GUID_TYPE
    if _GUID_TYPE is None:
        import ctypes
        class GUID(ctypes.Structure):
            _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]
        _GUID_TYPE = GUID
    return _GUID_TYPE


def _com(ptr: Any, slot: int, restype: Any, argtypes: list[Any], *args: Any) -> Any:
    import ctypes
    if not ptr:
        raise VideoError("Media Foundation returned a null COM interface")
    table = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    method = prototype(table[slot])
    return method(ptr, *args)


def _hr(hr: int, what: str) -> None:
    if hr < 0:
        raise VideoError(f"Media Foundation {what} failed (HRESULT 0x{hr & 0xFFFFFFFF:08X})")


class _MediaFoundationWriter:
    """Thin COM bridge to the Windows built-in MP4 sink writer."""
    # Media Foundation attribute keys and standard media subtypes.
    KEYS = {
        "major": "48eba18e-f8c9-4687-bf11-0a74c9f96a8f", "subtype": "f7e34c9a-42e8-4714-b74b-cb29d72c35e5",
        "bitrate": "20332624-fb0d-4d9e-bd0d-cbf6786c102e", "interlace": "e2724bb8-e676-4806-b4b2-a8d6efb44ccd",
        "size": "1652c33d-d6b2-4012-b834-72030849a37d", "rate": "c459a2e8-3d2c-4e44-b132-fee5156c7bb0",
        "aspect": "c6376a1e-8d0a-4027-be45-6d9a0ad39bb6", "independent": "c9173739-5e56-461c-b713-46fb995cb95f",
        "channels": "37e48bf5-645e-4c5b-89de-ada9e29b696a", "sample_rate": "5faeeae7-0290-4c31-9e8a-c534f68d9dba",
        "avg_bytes": "1aab75c8-cfef-451c-ab95-ac034b8e1731", "block_align": "322de230-9eeb-43bd-ab7a-ff412251541d",
        "bits": "f2deb57f-40fa-4764-aa33-ed4f2d1ff669",
    }
    TYPES = {"video": "73646976-0000-0010-8000-00aa00389b71", "audio": "73647561-0000-0010-8000-00aa00389b71",
             "h264": "34363248-0000-0010-8000-00aa00389b71", "rgb32": "00000016-0000-0010-8000-00aa00389b71",
             "pcm": "00000001-0000-0010-8000-00aa00389b71", "aac": "00001610-0000-0010-8000-00aa00389b71"}

    def __init__(self, output: Path, include_audio: bool, sample_rate: int = 0, channels: int = 0) -> None:
        if os.name != "nt":
            raise VideoError("H.264 rendering requires Windows Media Foundation on this system")
        import ctypes
        self.ctypes = ctypes
        self.mfplat = ctypes.WinDLL("mfplat.dll")
        self.mfreadwrite = ctypes.WinDLL("mfreadwrite.dll")
        self.mfplat.MFStartup.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        self.mfplat.MFStartup.restype = ctypes.c_long
        self.mfplat.MFShutdown.argtypes = []
        self.mfplat.MFShutdown.restype = ctypes.c_long
        self.mfplat.MFCreateMediaType.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        self.mfplat.MFCreateMediaType.restype = ctypes.c_long
        self.mfplat.MFCreateMemoryBuffer.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
        self.mfplat.MFCreateMemoryBuffer.restype = ctypes.c_long
        self.mfplat.MFCreateSample.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        self.mfplat.MFCreateSample.restype = ctypes.c_long
        self.mfreadwrite.MFCreateSinkWriterFromURL.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        self.mfreadwrite.MFCreateSinkWriterFromURL.restype = ctypes.c_long
        _hr(self.mfplat.MFStartup(0x00020070, 0), "startup")
        self.writer = ctypes.c_void_p()
        self.output = output
        output.parent.mkdir(parents=True, exist_ok=True)
        _hr(self.mfreadwrite.MFCreateSinkWriterFromURL(str(output), None, None, ctypes.byref(self.writer)), "sink-writer creation")
        self.video_stream = self._add_video_stream()
        self.audio_stream = self._add_audio_stream(sample_rate, channels) if include_audio else None
        self._check_sink_hr(_com(self.writer, 5, ctypes.c_long, []), "begin writing")

    def _new_type(self) -> Any:
        import ctypes
        result = ctypes.c_void_p()
        _hr(self.mfplat.MFCreateMediaType(ctypes.byref(result)), "media-type creation")
        return result

    def _set_guid(self, media: Any, key: str, value: str) -> None:
        guid_type = _guid_type()
        key_guid, value_guid = _guid(self.KEYS[key]), _guid(self.TYPES[value])
        _hr(_com(media, 24, self.ctypes.c_long, [self.ctypes.POINTER(guid_type), self.ctypes.POINTER(guid_type)], self.ctypes.byref(key_guid), self.ctypes.byref(value_guid)), "media-type GUID")

    def _set_u32(self, media: Any, key: str, value: int) -> None:
        g = _guid(self.KEYS[key])
        _hr(_com(media, 21, self.ctypes.c_long, [self.ctypes.POINTER(g.__class__), self.ctypes.c_uint32], self.ctypes.byref(g), value), "media-type integer")

    def _set_u64(self, media: Any, key: str, value: int) -> None:
        g = _guid(self.KEYS[key])
        _hr(_com(media, 22, self.ctypes.c_long, [self.ctypes.POINTER(g.__class__), self.ctypes.c_uint64], self.ctypes.byref(g), value), "media-type ratio")

    def _add_stream(self, media: Any) -> int:
        stream = self.ctypes.c_uint32()
        _hr(_com(self.writer, 3, self.ctypes.c_long, [self.ctypes.c_void_p, self.ctypes.POINTER(self.ctypes.c_uint32)], media, self.ctypes.byref(stream)), "add stream")
        return stream.value

    def _add_video_stream(self) -> int:
        output = self._new_type()
        self._set_guid(output, "major", "video")
        self._set_guid(output, "subtype", "h264")
        self._set_u32(output, "bitrate", 8_000_000)
        self._set_u32(output, "interlace", 2)
        self._set_u64(output, "size", (WIDTH << 32) | HEIGHT)
        self._set_u64(output, "rate", (FPS << 32) | 1)
        self._set_u64(output, "aspect", (1 << 32) | 1)
        self._set_u32(output, "independent", 1)
        stream = self._add_stream(output)
        source = self._new_type()
        self._set_guid(source, "major", "video")
        self._set_guid(source, "subtype", "rgb32")
        self._set_u32(source, "interlace", 2)
        self._set_u64(source, "size", (WIDTH << 32) | HEIGHT)
        self._set_u64(source, "rate", (FPS << 32) | 1)
        self._set_u64(source, "aspect", (1 << 32) | 1)
        _hr(_com(self.writer, 4, self.ctypes.c_long, [self.ctypes.c_uint32, self.ctypes.c_void_p, self.ctypes.c_void_p], stream, source, None), "configure video input")
        self._release(source)
        self._release(output)
        return stream

    def _add_audio_stream(self, rate: int, channels: int) -> int:
        output = self._new_type()
        self._set_guid(output, "major", "audio")
        self._set_guid(output, "subtype", "aac")
        self._set_u32(output, "channels", channels)
        self._set_u32(output, "sample_rate", rate)
        self._set_u32(output, "avg_bytes", 20_000)
        stream = self._add_stream(output)
        source = self._new_type()
        self._set_guid(source, "major", "audio")
        self._set_guid(source, "subtype", "pcm")
        self._set_u32(source, "channels", channels)
        self._set_u32(source, "sample_rate", rate)
        self._set_u32(source, "bits", 16)
        self._set_u32(source, "block_align", channels * 2)
        self._set_u32(source, "avg_bytes", rate * channels * 2)
        _hr(_com(self.writer, 4, self.ctypes.c_long, [self.ctypes.c_uint32, self.ctypes.c_void_p, self.ctypes.c_void_p], stream, source, None), "configure audio input")
        self._release(source)
        self._release(output)
        return stream

    def _check_sink_hr(self, hr: int, what: str) -> None:
        _hr(hr, what)

    def _release(self, ptr: Any) -> None:
        if ptr:
            _com(ptr, 2, self.ctypes.c_ulong, [])

    def _write(self, stream: int, data: bytes, time_100ns: int, duration_100ns: int) -> None:
        buffer, sample = self.ctypes.c_void_p(), self.ctypes.c_void_p()
        _hr(self.mfplat.MFCreateMemoryBuffer(len(data), self.ctypes.byref(buffer)), "buffer creation")
        try:
            address = self.ctypes.POINTER(self.ctypes.c_ubyte)()
            maximum, current = self.ctypes.c_uint32(), self.ctypes.c_uint32()
            _hr(_com(buffer, 3, self.ctypes.c_long, [self.ctypes.POINTER(self.ctypes.POINTER(self.ctypes.c_ubyte)), self.ctypes.POINTER(self.ctypes.c_uint32), self.ctypes.POINTER(self.ctypes.c_uint32)], self.ctypes.byref(address), self.ctypes.byref(maximum), self.ctypes.byref(current)), "buffer lock")
            try:
                self.ctypes.memmove(address, data, len(data))
            finally:
                _hr(_com(buffer, 4, self.ctypes.c_long, []), "buffer unlock")
            _hr(_com(buffer, 6, self.ctypes.c_long, [self.ctypes.c_uint32], len(data)), "buffer length")
            _hr(self.mfplat.MFCreateSample(self.ctypes.byref(sample)), "sample creation")
            _hr(_com(sample, 42, self.ctypes.c_long, [self.ctypes.c_void_p], buffer), "sample buffer attach")
            _hr(_com(sample, 36, self.ctypes.c_long, [self.ctypes.c_int64], time_100ns), "sample timestamp")
            _hr(_com(sample, 38, self.ctypes.c_long, [self.ctypes.c_int64], duration_100ns), "sample duration")
            _hr(_com(self.writer, 6, self.ctypes.c_long, [self.ctypes.c_uint32, self.ctypes.c_void_p], stream, sample), "write sample")
        finally:
            self._release(sample)
            self._release(buffer)

    def write_video(self, image: Image.Image, frame_index: int) -> None:
        oriented = _media_foundation_frame(image)
        data = oriented.tobytes("raw", "BGRX")
        self._write(self.video_stream, data, frame_index * 10_000_000 // FPS, 10_000_000 // FPS)

    def write_audio(self, data: bytes, start_sample: int, sample_count: int, rate: int) -> None:
        self._write(self.audio_stream, data, start_sample * 10_000_000 // rate, sample_count * 10_000_000 // rate)

    def finish(self) -> None:
        try:
            _hr(_com(self.writer, 11, self.ctypes.c_long, []), "finalize MP4")
        finally:
            self._release(self.writer)
            self.writer = None
            self.mfplat.MFShutdown()


def audio_info(path: Path) -> dict[str, Any]:
    try:
        with wave.open(str(path), "rb") as wav:
            if wav.getcomptype() != "NONE" or wav.getsampwidth() != 2:
                raise VideoError("narration WAV must be uncompressed 16-bit PCM")
            info = {"channels": wav.getnchannels(), "sample_rate": wav.getframerate(), "frames": wav.getnframes(),
                    "duration_seconds": round(wav.getnframes() / wav.getframerate(), 3), "sample_width": wav.getsampwidth()}
    except (wave.Error, OSError) as exc:
        raise VideoError(f"could not read narration WAV: {exc}") from exc
    if info["channels"] not in {1, 2} or info["sample_rate"] < 16000 or info["sample_rate"] > 96000:
        raise VideoError("narration must be mono/stereo PCM sampled from 16–96 kHz")
    return info


def _normalized_pcm16(path: Path) -> tuple[bytes, dict[str, Any]]:
    info = audio_info(path)
    with wave.open(str(path), "rb") as wav:
        data = wav.readframes(wav.getnframes())
    samples = struct.unpack("<" + "h" * (len(data) // 2), data)
    peak = max((abs(value) for value in samples), default=0)
    target = 29_170  # approximately -1 dBFS
    gain = min(target / peak, 8.0) if peak else 1.0
    normalized = struct.pack("<" + "h" * len(samples), *(max(-32768, min(32767, round(value * gain))) for value in samples))
    info.update({"peak_before_normalization": peak / 32768, "gain_applied": round(gain, 4), "normalization_target_dbfs": -1})
    return normalized, info


def _audio_path() -> Path | None:
    expected = safe_project_path("audio/narration.wav")
    if expected.is_file():
        return expected
    for name in ("narration.mp3", "narration.m4a"):
        candidate = safe_project_path(Path("audio") / name)
        if candidate.is_file():
            raise VideoError(f"found {name}, but this environment has no FFmpeg decoder; provide 16-bit PCM narration.wav")
    return None


def _write_mp4(frames: list[dict[str, Any]], output: Path, fps: int = FPS, audio_file: Path | None = None) -> dict[str, Any]:
    output.unlink(missing_ok=True)
    rate = channels = 0
    audio: bytes | None = None
    if audio_file:
        audio, info = _normalized_pcm16(audio_file)
        rate, channels = info["sample_rate"], info["channels"]
    writer = _MediaFoundationWriter(output, audio_file is not None, rate, channels)
    # Use rounded absolute boundaries so rounding small subtitle segments cannot
    # accumulate into a shortened video (for example 89.933s instead of 90s).
    frames_per_scene = [round(item["scene"]["end_seconds"] * fps) - round(item["scene"]["start_seconds"] * fps) for item in frames]
    total_frames = sum(frames_per_scene)
    try:
        audio_cursor = 0
        samples = len(audio) // (channels * 2) if audio is not None else 0
        for index in range(total_frames):
            image_index = bisect_boundary(index, frames_per_scene)
            writer.write_video(frames[image_index]["image"], index)
            if audio is not None:
                target_samples = min(samples, round((index + 1) * rate / fps))
                if target_samples > audio_cursor:
                    chunk = audio[audio_cursor * channels * 2:target_samples * channels * 2]
                    writer.write_audio(chunk, audio_cursor, target_samples - audio_cursor, rate)
                    audio_cursor = target_samples
        if audio is not None and audio_cursor < samples:
            remaining = samples - audio_cursor
            writer.write_audio(audio[audio_cursor * channels * 2:], audio_cursor, remaining, rate)
    finally:
        writer.finish()
    return {"frames": total_frames, "fps": fps, "duration_seconds": round(total_frames / fps, 3), "audio": bool(audio_file), "audio_info": info if audio_file else None}


def _cumulative(values: list[int]) -> list[int]:
    result = []
    total = 0
    for value in values:
        total += value
        result.append(total)
    return result


def bisect_boundary(frame_index: int, frames_per_scene: list[int]) -> int:
    cumulative = _cumulative(frames_per_scene)
    for i, boundary in enumerate(cumulative):
        if frame_index < boundary:
            return i
    raise VideoError("frame index exceeded the storyboard duration")


def _mp4_boxes(data: bytes, start: int = 0, end: int | None = None) -> list[tuple[int, int, str]]:
    end = len(data) if end is None else end
    boxes = []
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8].decode("latin1")
        header = 8
        if size == 1 and pos + 16 <= end:
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            break
        boxes.append((pos, size, kind))
        pos += size
    return boxes


def inspect_mp4(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    if len(data) < 32 or b"ftyp" not in data[:32]:
        raise VideoError("output is not a recognizable MP4 file")
    top = _mp4_boxes(data)
    tracks = []
    mvhd = None
    for pos, size, kind in top:
        if kind == "moov":
            for p, s, k in _mp4_boxes(data, pos + 8, pos + size):
                if k == "mvhd":
                    body = data[p + 8:p + s]
                    version = body[0]
                    if version == 1:
                        timescale = int.from_bytes(body[20:24], "big"); duration = int.from_bytes(body[24:32], "big")
                    else:
                        timescale = int.from_bytes(body[12:16], "big"); duration = int.from_bytes(body[16:20], "big")
                    mvhd = duration / timescale if timescale else None
                elif k == "trak":
                    trak = {"sample_entries": [], "duration_seconds": None, "width": None, "height": None, "frame_count": None, "frame_delta": None}
                    for tp, ts, tk in _mp4_boxes(data, p + 8, p + s):
                        if tk == "tkhd":
                            b = data[tp + 8:tp + ts]; version = b[0]
                            trak["width"] = int.from_bytes(b[-8:-4], "big") >> 16
                            trak["height"] = int.from_bytes(b[-4:], "big") >> 16
                        elif tk == "mdia":
                            for mp, ms, mk in _mp4_boxes(data, tp + 8, tp + ts):
                                if mk == "mdhd":
                                    b = data[mp + 8:mp + ms]; ver = b[0]
                                    scale = int.from_bytes(b[20:24], "big") if ver == 1 else int.from_bytes(b[12:16], "big")
                                    dur = int.from_bytes(b[24:32], "big") if ver == 1 else int.from_bytes(b[16:20], "big")
                                    trak["duration_seconds"] = dur / scale if scale else None
                                    trak["timescale"] = scale
                                elif mk == "minf":
                                    for ip, ins, ik in _mp4_boxes(data, mp + 8, mp + ms):
                                        if ik == "stbl":
                                            for sp, ss, sk in _mp4_boxes(data, ip + 8, ip + ins):
                                                body = data[sp + 8:sp + ss]
                                                if sk == "stsd":
                                                    n = int.from_bytes(body[4:8], "big"); cursor = 8
                                                    for _ in range(n):
                                                        entry_size = int.from_bytes(body[cursor:cursor + 4], "big")
                                                        trak["sample_entries"].append(body[cursor + 4:cursor + 8].decode("latin1"))
                                                        cursor += entry_size
                                                elif sk == "stts" and len(body) >= 16:
                                                    entries = int.from_bytes(body[4:8], "big")
                                                    counts = []
                                                    deltas = []
                                                    for entry_index in range(entries):
                                                        offset = 8 + entry_index * 8
                                                        if offset + 8 <= len(body):
                                                            counts.append(int.from_bytes(body[offset:offset + 4], "big"))
                                                            deltas.append(int.from_bytes(body[offset + 4:offset + 8], "big"))
                                                    trak["frame_count"] = sum(counts)
                                                    trak["frame_delta"] = deltas[0] if deltas else None
                    trak["kind"] = "video" if "avc1" in trak["sample_entries"] else ("audio" if "mp4a" in trak["sample_entries"] else "unknown")
                    tracks.append(trak)
    video = next((t for t in tracks if t["kind"] == "video"), None)
    if not video:
        raise VideoError("MP4 has no H.264 video track")
    fps = round(video["timescale"] / video["frame_delta"], 3) if video.get("timescale") and video.get("frame_delta") else None
    result = {"container": "MP4", "duration_seconds": round(mvhd or video.get("duration_seconds") or 0, 3),
              "width": video["width"], "height": video["height"], "frame_rate": fps, "video_codec": "H.264" if "avc1" in video["sample_entries"] else "NOT_H264",
              "audio_codec": "AAC" if any(t["kind"] == "audio" for t in tracks) else "NONE", "tracks": tracks, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return result


def _privacy_scan(storyboard: dict[str, Any], assets: dict[str, dict[str, Any]]) -> list[str]:
    text = "\n".join([s["title"] + " " + s["narration"] + " " + " ".join(s.get("callouts", [])) for s in storyboard["scenes"]])
    issues = []
    if re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", text, re.I):
        issues.append("email address present in storyboard")
    if re.search(r"(?:\+?\d[\d ()-]{8,}\d)", text):
        issues.append("phone-like string present in storyboard")
    if re.search(r"(?i)(?:api[_-]?key|access[_-]?token|password)\s*[:=]", text):
        issues.append("secret-like label present in storyboard")
    for asset in assets.values():
        if asset.get("data_sensitivity") not in {"synthetic", "public_safe"}:
            issues.append(f"asset {asset['id']} has unapproved sensitivity")
    return issues


def _scan_public_copy() -> dict[str, Any]:
    paths = [PROJECT / "project.json", PROJECT / "README.md", PROJECT / "script" / "narration.md",
             PROJECT / "storyboard" / "storyboard.json", PROJECT / "audio" / "recording-guide.md",
             PROJECT / "assets" / "asset-manifest.json", PROJECT / "subtitles" / "denis-bui-ai-evaluation-en.srt"]
    issues: list[str] = []
    missing = [str(path.relative_to(PROJECT)) for path in paths if not path.is_file()]
    if missing:
        return {"status": "NOT_VERIFIED", "issues": ["missing public-copy file: " + p for p in missing]}
    for path in paths:
        content = path.read_text(encoding="utf-8")
        if re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", content, re.I):
            issues.append(f"email-like string in {path.relative_to(PROJECT)}")
        if re.search(r"(?i)(?:api[_-]?key|access[_-]?token|password)\s*[:=]", content):
            issues.append(f"secret-like string in {path.relative_to(PROJECT)}")
        if re.search(r"(?i)(?:[A-Z]:\\|file:///(?:users|home)/)", content):
            issues.append(f"absolute local path in {path.relative_to(PROJECT)}")
    return {"status": "CURRENT_PASS" if not issues else "FAIL", "files_scanned": len(paths), "issues": issues}


def _visual_review_status(video_sha256: str | None = None) -> str:
    path = safe_project_path("evidence/visual-review.json")
    if not path.is_file():
        return "NOT_VERIFIED"
    try:
        review = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "NOT_VERIFIED"
    contact = safe_project_path("output/scene-contact-sheet.png")
    storyboard = safe_project_path("storyboard/storyboard.json")
    if not contact.is_file() or not storyboard.is_file():
        return "NOT_VERIFIED"
    expected = {
        "video_sha256": video_sha256,
        "contact_sheet_sha256": hashlib.sha256(contact.read_bytes()).hexdigest(),
        "storyboard_sha256": hashlib.sha256(storyboard.read_bytes()).hexdigest(),
    }
    return "CURRENT_PASS" if all(review.get(key) == value and value for key, value in expected.items()) and review.get("scenes_inspected") == len(load_storyboard()["scenes"]) else "NOT_VERIFIED"


def package_candidate() -> tuple[Path, str]:
    paths = [PROJECT / "project.json", PROJECT / "README.md", PROJECT / "script" / "narration.md",
             PROJECT / "storyboard" / "storyboard.json", PROJECT / "audio" / "recording-guide.md",
             PROJECT / "assets" / "asset-manifest.json", PROJECT / "subtitles" / "denis-bui-ai-evaluation-en.srt",
             PROJECT / "evidence" / "video-verification.json", PROJECT / "output" / "playback.html",
             PROJECT / "output" / "scene-contact-sheet.png", PROJECT / "output" / "denis-bui-ai-evaluation-preview.mp4"]
    visual_review = PROJECT / "evidence" / "visual-review.json"
    if visual_review.is_file():
        paths.append(visual_review)
    paths.extend(sorted((PROJECT / "assets" / "approved").glob("*.png")))
    paths.extend(sorted((PROJECT / "output" / "scenes").glob("*.png")))
    missing = [str(p.relative_to(PROJECT)) for p in paths if not p.is_file()]
    if missing:
        raise VideoError("cannot package; missing deliverables: " + ", ".join(missing))
    entries = [{"path": str(path.relative_to(PROJECT)).replace("\\", "/"), "bytes": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for path in paths]
    manifest = {"schema_version": 1, "project_code": "PAIPS-VIDEO-001", "version": "1.0.0", "status": "LOCAL_CANDIDATE",
                "external_publication": "DISABLED", "files": entries}
    manifest_path = safe_project_path("output/package-manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    archive = safe_project_path("output/PAIPS-VIDEO-001-local-candidate.zip")
    archive.unlink(missing_ok=True)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in paths:
            zf.write(path, arcname=str(path.relative_to(PROJECT)).replace("\\", "/"))
        zf.write(manifest_path, arcname="output/package-manifest.json")
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


def build(mode: str) -> dict[str, Any]:
    stage_assets()
    storyboard = load_storyboard()
    duration = validate_storyboard(storyboard)
    assets = resolve_assets()
    privacy = _privacy_scan(storyboard, assets)
    if privacy:
        raise VideoError("privacy scan failed: " + "; ".join(privacy))
    content_scan = _scan_public_copy()
    if content_scan["status"] != "CURRENT_PASS":
        raise VideoError("public-copy scan failed: " + "; ".join(content_scan["issues"]))
    frames, assets = build_frames()
    subtitle_path = safe_project_path("subtitles/denis-bui-ai-evaluation-en.srt")
    subtitle_path.parent.mkdir(parents=True, exist_ok=True)
    narration_file = _audio_path() if mode == "final" else None
    srt_duration = audio_info(narration_file)["duration_seconds"] if narration_file else None
    subtitle_path.write_text(make_srt(storyboard, srt_duration), encoding="utf-8")
    if mode == "final" and not narration_file:
        return {"status": "NOT_VERIFIED", "message": "Owner narration is absent; preview, scenes and editable estimated subtitles are ready.", "audio": "NOT_VERIFIED", "duration_seconds": duration, "contact_sheet": "output/scene-contact-sheet.png", "subtitles": str(subtitle_path.relative_to(PROJECT))}
    filename = "denis-bui-ai-evaluation-preview.mp4" if mode == "preview" else "denis-bui-ai-evaluation-introduction.mp4"
    output = safe_project_path(Path("output") / filename)
    output.unlink(missing_ok=True)
    audio_path = narration_file if mode == "final" else None
    playback = _playback_frames(storyboard, assets, srt_duration if audio_path else None)
    encoded = _write_mp4(playback, output, audio_file=audio_path)
    probe = inspect_mp4(output)
    checks = {
        "mp4_container": probe["container"] == "MP4", "h264_video": probe["video_codec"] == "H.264",
        "resolution_1920x1080": [probe["width"], probe["height"]] == [WIDTH, HEIGHT],
        "frame_rate_30": probe["frame_rate"] == FPS,
        "duration_85_to_100_seconds": 85 <= probe["duration_seconds"] <= 100,
        "audio_matches_request": probe["audio_codec"] == ("AAC" if audio_path else "NONE"),
        "nonzero_size": probe["bytes"] > 100_000,
    }
    script_text = (PROJECT / "script" / "narration.md").read_text(encoding="utf-8")
    script_approval = "OWNER_APPROVED_FOR_LOCAL_PRODUCTION" if "Owner-approved narration follows verbatim" in script_text else "NOT_VERIFIED"
    report = {"schema_version": 1, "project_code": "PAIPS-VIDEO-001", "refinement_code": "PAIPS-VIDEO-002-R1",
              "narration_version": storyboard.get("narration_version", "NOT_VERIFIED"),
              "script_sha256": hashlib.sha256(script_text.encode("utf-8")).hexdigest(),
              "project_slug": SLUG, "version": "1.0.0",
              "evidence_date": __import__("datetime").date.today().isoformat(), "status": "CURRENT_PASS" if all(checks.values()) else "FAIL",
              "engine": "Windows Media Foundation Sink Writer + Pillow", "ffmpeg_available": False, "audio_status": "CURRENT_PASS" if audio_path else "NOT_VERIFIED",
              "script_status": script_approval, "owner_provided_professional_claims": "NOT_INDEPENDENTLY_VERIFIED",
              "audio_note": "PCM WAV peak-normalized to -1 dBFS then encoded AAC." if audio_path else "No Owner narration recording supplied; this is a silent storyboard preview.",
              "subtitle_status": "NOT_VERIFIED_WORD_ALIGNMENT_ESTIMATED", "subtitle_note": "Editable short sequential English cues, maximum two lines; timing estimated from the storyboard and not aligned to recorded speech.",
              "storyboard_duration_seconds": duration, "encoded": encoded, "media": probe, "checks": checks,
              "assets": [{k: a.get(k) for k in ("id", "source", "source_type", "related_project", "approval_status", "data_sensitivity", "scene_usage", "actual_or_illustrative", "sha256")} for a in assets.values()],
              "privacy_scan": "CURRENT_PASS", "content_scan": content_scan,
              "visual_privacy_review": _visual_review_status(probe["sha256"]),
              "ffprobe_status": "NOT_INSTALLED; local MP4 box inspection used", "publication_authorized": False, "external_enabled": False}
    (PROJECT / "evidence" / "video-verification.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    package, package_sha256 = package_candidate()
    return {"status": report["status"], "video": str(output.relative_to(PROJECT)), "duration_seconds": probe["duration_seconds"], "bytes": probe["bytes"], "media": probe, "checks": checks, "report": "evidence/video-verification.json", "package": str(package.relative_to(PROJECT)), "package_sha256": package_sha256}


def verify() -> dict[str, Any]:
    storyboard = load_storyboard()
    assets = resolve_assets()
    privacy = _privacy_scan(storyboard, assets)
    content_scan = _scan_public_copy()
    preview = safe_project_path("output/denis-bui-ai-evaluation-preview.mp4")
    final = safe_project_path("output/denis-bui-ai-evaluation-introduction.mp4")
    frames_ok = all(safe_project_path(Path("output/scenes") / f"{s['id']}.png").is_file() for s in storyboard["scenes"])
    contact_sheet = safe_project_path("output/scene-contact-sheet.png")
    subtitle_path = safe_project_path("subtitles/denis-bui-ai-evaluation-en.srt")
    result: dict[str, Any] = {"storyboard_status": "CURRENT_PASS", "asset_status": "CURRENT_PASS", "privacy_issues": privacy,
                              "scene_frames_status": "CURRENT_PASS" if frames_ok else "NOT_VERIFIED",
                              "contact_sheet_status": "CURRENT_PASS" if contact_sheet.is_file() else "NOT_VERIFIED",
                              "subtitle_status": "CURRENT_PASS" if subtitle_path.is_file() else "NOT_VERIFIED",
                              "narration_status": "CURRENT_PASS" if (PROJECT / "audio" / "narration.wav").is_file() else "NOT_VERIFIED"}
    result["video_status"] = "NOT_VERIFIED"
    candidates = {}
    for label, path in (("preview", preview), ("final", final)):
        if path.is_file():
            media = inspect_mp4(path)
            checks = {"h264": media["video_codec"] == "H.264", "resolution": [media["width"], media["height"]] == [WIDTH, HEIGHT],
                      "fps": media["frame_rate"] == FPS, "duration": 85 <= media["duration_seconds"] <= 100,
                      "audio_expected": media["audio_codec"] == ("AAC" if label == "final" else "NONE")}
            candidates[label] = {"status": "CURRENT_PASS" if all(checks.values()) else "FAIL", "media": media, "checks": checks}
    result["video_candidates"] = candidates
    primary = "final" if "final" in candidates else ("preview" if "preview" in candidates else None)
    if primary:
        result["media"] = candidates[primary]["media"]
        result["media_checks"] = candidates[primary]["checks"]
        result["video_status"] = candidates[primary]["status"]
    result["content_scan"] = content_scan
    result["visual_review_status"] = _visual_review_status(result.get("media", {}).get("sha256"))
    result["overall"] = "CURRENT_PASS" if result["video_status"] == "CURRENT_PASS" and frames_ok and not privacy and subtitle_path.is_file() and content_scan["status"] == "CURRENT_PASS" and result["visual_review_status"] == "CURRENT_PASS" else "NOT_VERIFIED"
    package = safe_project_path("output/PAIPS-VIDEO-001-local-candidate.zip")
    result["package_status"] = "CURRENT_PASS" if package.is_file() else "NOT_VERIFIED"
    if package.is_file():
        result["package_sha256"] = hashlib.sha256(package.read_bytes()).hexdigest()
    result["publication_authorized"] = False
    return result


def initialize_registered_workflow() -> dict[str, Any]:
    """Attach this contract's local-only work item to the Studio registry."""
    from .core import get_project, update_project, now
    from .workflow import DEFAULT_LIMITS, initialize_workflow_state
    record = get_project(SLUG)
    metadata = {"project_code": "PAIPS-VIDEO-001", "project_slug": SLUG, "version": "1.0.0", "owner": "Denis Bui",
                "execution_mode": "LOCAL_ONLY", "external_publication": "DISABLED", "feature_freeze_preserved": True}
    record, _ = update_project(SLUG, metadata)
    acceptance = ["Fallback script recorded as proposed pending Owner review.", "Approved synthetic SAEL assets used for local composition only.",
                  "Silent preview MP4, editable SRT and scene contact sheet generated.", "H.264 1920x1080 30 FPS MP4 metadata verified.",
                  "No publication, external execution, confidential data, or frozen application changes."]
    state = {"schema_version": 1, "project_id": SLUG, "project_name": "AI Evaluation Freelancer Introduction",
             "canonical_repository": str(PROJECT.resolve()), "revision": 1, "milestone": "PAIPS-VIDEO-001-LOCAL-PRODUCTION",
             "product_status": {"version": "1.0.0", "owner": "Denis Bui", "readiness": "LOCAL_VIDEO_CANDIDATE",
                                "execution_mode": "LOCAL_ONLY", "external_publication": "DISABLED", "narration": "NOT_VERIFIED"},
             "source_revision": "NOT_APPLICABLE_LOCAL_ASSET_SNAPSHOT", "deployed_source_versions": [],
             "backlog": [{"id": "video-production", "title": "Produce local AI Evaluation introduction video", "priority": "P1",
                          "dependencies": [], "status": "READY", "evidence_status": "NOT_VERIFIED", "authorization_class": "LOCAL_ONLY",
                          "acceptance": acceptance}],
             "work_items": [{"id": "video-production", "title": "Produce local AI Evaluation introduction video", "priority": "P1",
                             "priority_rank": 1, "dependencies": [], "status": "READY", "evidence_status": "NOT_VERIFIED",
                             "authorization_class": "LOCAL_ONLY", "acceptance": acceptance,
                             "accepted_by": "Explicit Product Owner authorization in PAIPS-VIDEO-001 contract"}],
             "release_status": "NOT_VERIFIED", "owner_decisions": [{"decision": "Local video production authorized; external publication disabled.",
                                   "status": "CURRENT_PASS", "source": "User supplied PAIPS-VIDEO-001 sections 16–17."}],
             "authorization": {"external_enabled": False, "oauth_consent": False, "google_workspace_write": False, "crm_owner_demo_write": False,
                               "deployment": False, "sharing_change": False, "marketplace_actions": False, "git_push": False, "paid_api_budget_usd": 0},
             "external_dependencies": [], "blockers": [], "next_authorized_action": "Render a silent local MP4 preview and verify the scene frames.",
             "last_successful_checkpoint": None, "evidence": [],
             "run_limits": {**DEFAULT_LIMITS, "external_enabled": False, "paid_api_budget_usd": 0},
             "created_at": now(), "updated_at": now()}
    initialized, created = initialize_workflow_state(SLUG, state)
    return {"registry_project_id": SLUG, "project_code": "PAIPS-VIDEO-001", "workflow_initialized": created,
            "project_registration": record, "workflow_revision": initialized["revision"], "external_enabled": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m studio video", description="Build or verify the local AI Evaluation Introduction video")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build"); b.add_argument("project", choices=[SLUG]); mode = b.add_mutually_exclusive_group(required=True); mode.add_argument("--preview", action="store_true"); mode.add_argument("--final", action="store_true")
    v = sub.add_parser("verify"); v.add_argument("project", choices=[SLUG])
    a = parser.parse_args(argv)
    try:
        result = build("preview" if getattr(a, "preview", False) else "final") if a.command == "build" else verify()
        print(json.dumps(result, indent=2, ensure_ascii=False))
        status = result.get("status", result.get("overall", "NOT_VERIFIED"))
        return 0 if status == "CURRENT_PASS" else (2 if status == "NOT_VERIFIED" else 1)
    except (VideoError, OSError, RuntimeError) as exc:
        print(json.dumps({"status": "FAIL", "error": str(exc)}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1
