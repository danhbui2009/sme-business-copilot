"""Small, local FFmpeg adapter for the evergreen introduction workflow.

Tool resolution is pinned to the verified repository-local manifest. Commands are
always passed as argv (never through a shell), inputs are not modified, and a
candidate is promoted only after decoded-stream checks pass.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "projects" / "ai-evaluation-introduction"
MANIFEST = ROOT / "tools" / "ffmpeg" / "toolchain-manifest.json"
WIDTH, HEIGHT, FPS, FRAMES = 1920, 1080, 30, 1800


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def resolve_toolchain() -> dict[str, Any]:
    if not MANIFEST.is_file():
        raise RuntimeError("Pinned FFmpeg toolchain manifest is missing")
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    resolved: dict[str, Any] = {"manifest": data}
    for key in ("ffmpeg", "ffprobe"):
        info = data["executables"][key]
        path = (ROOT / info["path"]).resolve()
        if not path.is_relative_to((ROOT / "tools" / "ffmpeg").resolve()) or not path.is_file():
            raise RuntimeError(f"Configured {key} executable is missing or outside tools/ffmpeg")
        if _sha256(path) != info["sha256"]:
            raise RuntimeError(f"Configured {key} executable hash mismatch")
        resolved[key] = path
    version = subprocess.run([str(resolved["ffmpeg"]), "-hide_banner", "-version"], capture_output=True, text=True, check=True).stdout.splitlines()[0]
    expected = data["version"]
    if expected not in version:
        raise RuntimeError(f"Configured FFmpeg version mismatch: expected {expected}")
    resolved["version_output"] = version
    return resolved


def _run(exe: Path, args: list[str], *, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    result = subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=timeout, shell=False)
    if result.returncode:
        detail = (result.stderr or result.stdout)[-5000:]
        # Avoid leaking machine-specific paths from failed command diagnostics.
        detail = detail.replace(str(ROOT), "<workspace>")
        detail = re.sub(r"(?i)\b[A-Z]:\\[^\r\n\"']+", "<local-path>", detail)
        raise RuntimeError(f"{exe.name} failed ({result.returncode}): {detail}")
    return result


def probe(path: Path) -> dict[str, Any]:
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Media input does not exist: {path.name}")
    tc = resolve_toolchain()
    raw = _run(tc["ffprobe"], ["-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]).stdout
    data = json.loads(raw)
    streams = data.get("streams", [])
    if not any(x.get("codec_type") == "video" for x in streams):
        raise ValueError("Input has no video stream")
    if not any(x.get("codec_type") == "audio" for x in streams):
        raise ValueError("Input has no audio stream; authentic speech must be present")
    return data


def _fraction(value: str) -> float:
    try:
        a, b = value.split("/", 1)
        return float(a) / float(b) if float(b) else 0.0
    except (ValueError, AttributeError):
        return 0.0


def _safe_output(output: Path) -> Path:
    output = output.resolve()
    base = (PROJECT / "output").resolve()
    if not output.is_relative_to(base):
        raise ValueError("Output destination must remain inside this project's output directory")
    if output.exists():
        raise FileExistsError("Refusing to overwrite an existing video candidate")
    output.parent.mkdir(parents=True, exist_ok=True)
    return output


def _srt_cues(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8-sig")
    cues = []
    for block in re.split(r"\r?\n\s*\r?\n", text.strip()):
        lines = block.splitlines()
        if len(lines) < 3 or "-->" not in lines[1]:
            continue
        a, b = (x.strip() for x in lines[1].split("-->", 1))
        def seconds(ts: str) -> float:
            h, m, rest = ts.split(":")
            s, ms = rest.split(",")
            return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000
        cues.append({"start": seconds(a), "end": seconds(b), "text": "\n".join(lines[2:])})
    if not cues or any(len(c["text"].splitlines()) > 2 or c["end"] <= c["start"] for c in cues):
        raise ValueError("Subtitle file has no cues, invalid timing, or a cue over two lines")
    if any(a["end"] > b["start"] for a, b in zip(cues, cues[1:])):
        raise ValueError("Subtitle cues overlap")
    return cues


def _overlay_pngs(storyboard: dict[str, Any], cues: list[dict[str, Any]], work: Path, synthetic_test: bool = False) -> list[tuple[Path, float, float]]:
    from PIL import Image, ImageDraw
    from .video_evergreen import _font, _wrap
    overlays: list[tuple[Path, float, float]] = []
    for scene in storyboard["scenes"]:
        im = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        draw = ImageDraw.Draw(im)
        t0, t1 = scene["start_seconds"], scene["end_seconds"]
        if synthetic_test:
            draw.rounded_rectangle((90, 55, 820, 112), radius=12, fill=(255, 247, 220, 238), outline=(180, 130, 20, 255), width=2)
            draw.text((112, 68), "SYNTHETIC MEDIA PIPELINE TEST - NOT OWNER FOOTAGE", font=_font(22, True), fill="#4D421D")
        if scene["composition_mode"] == "PRESENTER_WITH_GRAPHICS":
            draw.rounded_rectangle((1190, 245, 1810, 850), radius=24, fill=(18, 58, 47, 238))
            title = scene["title"].upper()
            draw.text((1230, 276), title, font=_font(34, True), fill="white")
            for i, item in enumerate(scene.get("graphics", [])):
                label = item if isinstance(item, str) else str(item)
                y = 360 + i * 110
                if y > 770:
                    break
                draw.rounded_rectangle((1230, y, 1770, y + 74), radius=15, fill=(255, 255, 255, 242))
                lines = _wrap(draw, label, _font(27, True), 490)
                draw.multiline_text((1260, y + 12), "\n".join(lines[:2]), font=_font(27, True), fill="#202925", spacing=3)
        # A modest nameplate on first and last scenes only.
        if scene["id"] in {"scene-01-personal-introduction", "scene-08-personal-closing"}:
            draw.rounded_rectangle((90, 790, 620, 880), radius=18, fill=(18, 58, 47, 230))
            draw.text((122, 804), "DENIS BUI", font=_font(42, True), fill="white")
        path = work / f"scene-{scene['id']}.png"
        im.save(path)
        overlays.append((path, t0, t1))
    for i, cue in enumerate(cues):
        im = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        draw = ImageDraw.Draw(im)
        draw.rounded_rectangle((180, 910, 1740, 1030), radius=18, fill=(255, 255, 255, 238), outline=(18, 58, 47, 255), width=3)
        lines = cue["text"].splitlines()
        font = _font(38, True)
        bbox = draw.multiline_textbbox((0, 0), "\n".join(lines), font=font, spacing=3, align="center")
        y = 970 - (bbox[3] - bbox[1]) / 2
        draw.multiline_text(((WIDTH - (bbox[2] - bbox[0])) / 2, y), "\n".join(lines), font=font, fill="#202925", spacing=3, align="center")
        path = work / f"caption-{i:03d}.png"
        im.save(path)
        overlays.append((path, float(cue["start"]), float(cue["end"])))
    return overlays


def _make_filter(storyboard: dict[str, Any], overlays: list[tuple[Path, float, float]], source_start: float = 0.0, video_start_time: float = 0.0, synthetic_test: bool = False, source_duration: float | None = None, normalize_audio: bool = False) -> tuple[str, str, str]:
    chains = ["[0:v]split=8" + "".join(f"[vsrc{i}]" for i in range(8)), "[0:a]asplit=8" + "".join(f"[asrc{i}]" for i in range(8))]
    vlabels, alabels = [], []
    for i, scene in enumerate(storyboard["scenes"]):
        start = video_start_time + source_start + scene["start_seconds"]
        end = video_start_time + source_start + scene["end_seconds"]
        label = f"v{i}"
        if scene["composition_mode"] == "TALKING_HEAD":
            fit = "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,setsar=1"
        else:
            fit = "scale=1120:1080:force_original_aspect_ratio=decrease,pad=1120:1080:(ow-iw)/2:(oh-ih)/2:color=0xEAF0EC,setsar=1,pad=1920:1080:0:0:color=0xF4F7F5"
        chains.append(f"[vsrc{i}]trim=start={start}:end={end},setpts=PTS-STARTPTS,fps=30,{fit}[base{i}]")
        cur = f"base{i}"
        # Scene overlay input indexes are assigned after the source input.
        scene_input = 1 + i
        nxt = f"sc{i}"
        chains.append(f"[{cur}][{scene_input}:v]overlay=0:0:shortest=1[{nxt}]")
        cur = nxt
        # Subtitle inputs are enabled at their output timeline times.
        for oi, (_, cstart, cend) in enumerate(overlays[len(storyboard['scenes']):], start=1 + len(storyboard["scenes"])):
            if cstart >= scene["end_seconds"] or cend <= scene["start_seconds"]:
                continue
            subout = f"s{i}_{oi}"
            local_start = max(0.0, cstart - scene["start_seconds"])
            local_end = min(float(scene["end_seconds"] - scene["start_seconds"]), cend - scene["start_seconds"])
            chains.append(f"[{cur}][{oi}:v]overlay=0:0:enable='between(t,{local_start:.3f},{local_end:.3f})':eof_action=pass[{subout}]")
            cur = subout
        if synthetic_test:
            test_marks = {"scene-02-professional-foundation": (1.0, 500), "scene-05-applied-capabilities": (0.0, 300), "scene-08-personal-closing": (4.0, 500)}
            if scene["id"] in test_marks:
                mark_t, mark_y = test_marks[scene["id"]]
                marked = f"mark{i}"
                chains.append(f"[{cur}]drawbox=x=40:y={mark_y}:w=120:h=120:color=magenta:t=fill:enable='between(t,{mark_t:.3f},{mark_t + .20:.3f})'[{marked}]")
                cur = marked
        scene_duration = float(scene["end_seconds"] - scene["start_seconds"])
        source_segment_end = source_start + float(scene["end_seconds"])
        tail_pad = max(0.0, source_segment_end - source_duration) if source_duration is not None and i == len(storyboard["scenes"]) - 1 else 0.0
        if tail_pad > 0:
            chains.append(f"[{cur}]tpad=stop_mode=clone:stop_duration={tail_pad:.6f}[tail{i}]")
            cur = f"tail{i}"
        chains.append(f"[{cur}]setpts=PTS-STARTPTS[{label}]")
        al = f"a{i}"
        # Preserve any audio/video stream start offset relative to the first video frame.
        audio_chain = f"[asrc{i}]atrim=start={start}:end={end},asetpts=PTS-{start}/TB"
        if tail_pad > 0:
            audio_chain += f",apad=pad_dur={tail_pad:.6f},atrim=duration={scene_duration:.6f}"
        audio_chain += f",aresample=48000[{al}]"
        chains.append(audio_chain)
        vlabels.append(f"[{label}]")
        alabels.append(f"[{al}]")
    inputs = "".join(v + a for v, a in zip(vlabels, alabels))
    chains.append(f"{inputs}concat=n={len(vlabels)}:v=1:a=1[vout][aconcat]")
    if normalize_audio:
        chains.append("[aconcat]loudnorm=I=-16:TP=-1.5:LRA=11[aout]")
    else:
        chains.append("[aconcat]anull[aout]")
    return ";".join(chains), "vout", "aout"


def compose(input_path: Path, output_path: Path, storyboard: dict[str, Any] | None = None, srt_path: Path | None = None, source_start: float = 0.0, synthetic_test: bool = False, duration_seconds: float | None = None, normalize_audio: bool = False) -> dict[str, Any]:
    """Compose source media to a storyboard-sized CFR presentation."""
    from .video_evergreen import load_storyboard
    tc = resolve_toolchain()
    input_path = input_path.resolve()
    if not input_path.is_file():
        raise FileNotFoundError(f"OWNER_INPUT_MISSING: place talking-head.mp4 at {input_path.name}")
    stream_info = probe(input_path)
    video = next(s for s in stream_info["streams"] if s.get("codec_type") == "video")
    audio = next(s for s in stream_info["streams"] if s.get("codec_type") == "audio")
    fps = _fraction(video.get("avg_frame_rate") or video.get("r_frame_rate", "0/1"))
    duration = float(video.get("duration") or stream_info["format"].get("duration", 0))
    video_start_time = float(video.get("start_time") or stream_info["format"].get("start_time", 0) or 0)
    storyboard = storyboard or load_storyboard()
    duration_seconds = float(duration_seconds if duration_seconds is not None else storyboard.get("duration_seconds", 60))
    frame_count = round(duration_seconds * FPS)
    if duration_seconds <= 0 or abs(frame_count / FPS - duration_seconds) > 1e-8:
        raise ValueError("Output duration must resolve to a whole number of 30 FPS frames")
    if abs(float(storyboard["scenes"][-1]["end_seconds"]) - duration_seconds) > 1e-6:
        raise ValueError("Storyboard end must equal requested output duration")
    # A short tail hold is allowed only as an explicit final-frame closing hold;
    # no source scene is looped or speech time-stretched.
    source_end = source_start + duration_seconds
    tail_pad = max(0.0, source_end - duration)
    if tail_pad > 3.0:
        raise ValueError(f"Source duration is {duration:.3f}s; at least {source_end:.3f}s is needed for this timeline (short by {tail_pad:.3f}s; closing holds over 3 seconds are refused)")
    if fps <= 0 or int(video.get("width", 0)) < 160 or int(video.get("height", 0)) < 160:
        raise ValueError("Unsupported video dimensions or frame rate")
    if not audio.get("codec_name"):
        raise ValueError("Input audio stream is invalid")
    target = _safe_output(output_path)
    with tempfile.TemporaryDirectory(prefix="paips-video-", dir=PROJECT / "output") as temp:
        work = Path(temp)
        cues = _srt_cues(srt_path or PROJECT / "subtitles" / "denis-bui-evergreen-introduction-en.srt")
        overlays = _overlay_pngs(storyboard, cues, work, synthetic_test=synthetic_test)
        filter_graph, vlabel, alabel = _make_filter(storyboard, overlays, source_start, video_start_time, synthetic_test=synthetic_test, source_duration=duration, normalize_audio=normalize_audio)
        args = ["-hide_banner", "-y", "-i", str(input_path)]
        for path, _, _ in overlays:
            args += ["-loop", "1", "-framerate", "30", "-i", str(path)]
        args += ["-filter_complex", filter_graph, "-map", f"[{vlabel}]", "-map", f"[{alabel}]",
                 "-frames:v", str(frame_count), "-r", "30", "-fps_mode", "cfr", "-c:v", "libx264", "-preset", "veryfast",
                 "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
                 "-movflags", "+faststart", "-t", f"{duration_seconds:.6f}", str(target)]
        try:
            _run(tc["ffmpeg"], args, timeout=1800)
            report = verify_output(target, full_decode=True, duration_seconds=duration_seconds)
            if report["status"] != "CURRENT_PASS":
                raise RuntimeError(f"Encoded output failed verification: {report['checks']}")
            return {"output": str(target.relative_to(PROJECT)).replace("\\", "/"), "sha256": _sha256(target), "bytes": target.stat().st_size, "duration_seconds": duration_seconds, "tail_hold_seconds": round(tail_pad, 6), "verification": report}
        except Exception:
            target.unlink(missing_ok=True)
            raise


def build_owner_final(input_path: Path, output_path: Path, notes_path: Path | None = None, duration_seconds: float = 60.0, storyboard_path: Path | None = None, srt_path: Path | None = None) -> dict[str, Any]:
    """Require an Owner timing/completeness attestation before trimming speech."""
    if not input_path.is_file():
        raise FileNotFoundError("OWNER_INPUT_MISSING: place authentic talking-head.mp4 in input/")
    notes_path = notes_path or PROJECT / "input" / "recording-notes.md"
    if not notes_path.is_file():
        raise ValueError("OWNER_TIMING_NOTES_REQUIRED: recording-notes.md must attest complete narration and speech start/end seconds")
    notes = notes_path.read_text(encoding="utf-8")
    def value(key: str) -> str | None:
        match = re.search(rf"(?im)^\s*{re.escape(key)}\s*:\s*(.+?)\s*$", notes)
        return match.group(1).strip() if match else None
    complete = value("narration_complete")
    start_s, end_s = value("speech_start_seconds"), value("speech_end_seconds")
    if complete != "true" or start_s is None or end_s is None:
        raise ValueError("OWNER_TIMING_NOTES_REQUIRED: set narration_complete: true and numeric speech_start_seconds / speech_end_seconds")
    try:
        start, end = float(start_s), float(end_s)
    except ValueError as exc:
        raise ValueError("OWNER_TIMING_NOTES_INVALID: speech boundaries must be numeric seconds") from exc
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
        raise ValueError("OWNER_TIMING_NOTES_INVALID: speech end must be after a nonnegative start")
    spoken_duration = end - start
    if spoken_duration > duration_seconds:
        raise ValueError(f"NARRATION_TIMING_CONFLICT: complete Owner-attested speech spans {spoken_duration:.3f}s and cannot fit the exact {duration_seconds:.3f}s output without alteration")
    source_meta = probe(input_path)
    source_video = next(s for s in source_meta["streams"] if s.get("codec_type") == "video")
    source_duration = float(source_video.get("duration") or source_meta["format"].get("duration", 0))
    if end > source_duration:
        raise ValueError(f"OWNER_TIMING_NOTES_INVALID: speech_end_seconds {end:.3f}s exceeds the {source_duration:.3f}s source video timeline")
    from .video_evergreen import load_storyboard
    storyboard = load_storyboard(storyboard_path) if storyboard_path else load_storyboard()
    result = compose(input_path, output_path, storyboard=storyboard, srt_path=srt_path, source_start=0.0, duration_seconds=duration_seconds, normalize_audio=True)
    result["owner_timing_attestation"] = {"narration_complete": True, "speech_start_seconds": start, "speech_end_seconds": end, "source_duration_seconds": source_duration, "attested_by": "Owner-provided recording-notes.md; not independently verified"}
    return result


def verify_output(path: Path, full_decode: bool = True, duration_seconds: float = 60.0) -> dict[str, Any]:
    tc = resolve_toolchain()
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(path.name)
    raw = _run(tc["ffprobe"], ["-v", "error", "-count_frames", "-show_streams", "-show_format", "-of", "json", str(path)]).stdout
    data = json.loads(raw)
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    expected_frames = round(duration_seconds * FPS)
    checks = {
        "container_mp4": "mp4" in data.get("format", {}).get("format_name", ""),
        "h264": v.get("codec_name") == "h264", "aac": a.get("codec_name") == "aac",
        "resolution": [v.get("width"), v.get("height")] == [WIDTH, HEIGHT],
        "frame_rate_30": v.get("avg_frame_rate") == "30/1" and v.get("r_frame_rate") == "30/1",
        "decoded_frame_count_exact": str(v.get("nb_read_frames")) == str(expected_frames),
        "video_duration_exact": abs(float(v.get("duration", 0)) - duration_seconds) < 0.0001,
        "audio_stream_present": bool(a), "no_unexpected_streams": len(streams) == 2,
        "audio_duration_bounded": duration_seconds - 0.2 <= float(a.get("duration", 0)) <= duration_seconds + 0.2,
    }
    decode = None
    if full_decode:
        r = subprocess.run([str(tc["ffmpeg"]), "-v", "error", "-i", str(path), "-f", "null", "-"], capture_output=True, text=True, timeout=900, shell=False)
        decode = {"returncode": r.returncode, "stderr": r.stderr[-1000:]}
        checks["full_decode_integrity"] = r.returncode == 0 and not r.stderr.strip()
    format_info = dict(data.get("format", {}))
    format_info.pop("filename", None)  # Do not persist machine-specific absolute paths into evidence.
    return {"status": "CURRENT_PASS" if all(checks.values()) else "FAIL", "checks": checks, "streams": streams, "format": format_info, "full_decode": decode}


def create_synthetic_fixture(output: Path) -> dict[str, Any]:
    tc = resolve_toolchain()
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError("Refusing to overwrite existing synthetic source fixture")
    # Source visual red markers and 1 kHz audio bursts share exact source timestamps.
    filters = "drawbox=x=20:y=180:w=100:h=100:color=magenta:t=fill:enable='between(t,5,5.20)',drawbox=x=20:y=180:w=100:h=100:color=magenta:t=fill:enable='between(t,30,30.20)',drawbox=x=20:y=180:w=100:h=100:color=magenta:t=fill:enable='between(t,59,59.20)'"
    args = ["-hide_banner", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=64",
            "-itsoffset", "0.020", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=64"]
    for _ in range(3):
        args += ["-itsoffset", "0.020", "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=0.20"]
    sync_graph = f"[0:v]{filters}[vout];[2:a]adelay=5000|5000[m1];[3:a]adelay=30000|30000[m2];[4:a]adelay=59000|59000[m3];[1:a][m1][m2][m3]amix=inputs=4:duration=first:normalize=0[aout]"
    args += ["-filter_complex", sync_graph, "-map", "[vout]", "-map", "[aout]", "-t", "64",
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", "-shortest", str(output)]
    _run(tc["ffmpeg"], args, timeout=900)
    return {"path": str(output.relative_to(PROJECT)).replace("\\", "/"), "sha256": _sha256(output), "bytes": output.stat().st_size,
            "label": "SYNTHETIC MEDIA PIPELINE TEST — NOT OWNER FOOTAGE", "source_marker_times_seconds": [5, 30, 59], "audio_source_start_offset_seconds": 0.020, "trim_start_seconds": 2}


def extract_scene_frames(path: Path, out_dir: Path) -> list[Path]:
    from .video_evergreen import load_storyboard
    tc = resolve_toolchain()
    sb = load_storyboard()
    out_dir.mkdir(parents=True, exist_ok=True)
    frames=[]
    for scene in sb["scenes"]:
        ts=(scene["start_seconds"]+scene["end_seconds"])/2
        dest=out_dir/f"{scene['id']}-decoded.png"
        _run(tc["ffmpeg"],["-y","-ss",f"{ts:.3f}","-i",str(path.resolve()),"-frames:v","1","-vf","scale=640:360:flags=lanczos","-update","1",str(dest)])
        frames.append(dest)
    return frames
