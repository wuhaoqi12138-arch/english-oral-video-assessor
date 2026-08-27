#!/usr/bin/env python3
"""Prepare a local video for an oral-assessment Skill.

This script is intentionally provider-neutral.  It verifies and decodes the
video locally, extracts a speech-friendly WAV and representative frames, and
writes a manifest describing what is actually available.  It does not upload
files or call a model API; a Pi/runtime video adapter must do that separately.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any, Iterable


DURATION_RE = re.compile(r"Duration:\s+(\d+):(\d+):(\d+(?:\.\d+)?)")
RESOLUTION_RE = re.compile(r"(?<!\d)(\d{2,5})x(\d{2,5})(?!\d)")
FPS_RE = re.compile(r"(?:,\s*)?(\d+(?:\.\d+)?)\s*fps\b")


def command_error(message: str, code: str = "ERROR") -> int:
    print(json.dumps({"ok": False, "code": code, "message": message}, ensure_ascii=False))
    return 1


def find_ffmpeg(explicit: str | None) -> str | None:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    for env_name in ("VIDEO_FFMPEG", "FFMPEG"):
        value = os.environ.get(env_name)
        if value:
            candidates.append(value)

    found = shutil.which("ffmpeg")
    if found:
        candidates.append(found)

    # imageio-ffmpeg is a useful portable fallback when installed.
    try:
        import imageio_ffmpeg  # type: ignore

        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass

    # The project machine has used this local, non-PATH location before.
    candidates.append(str(Path.home() / ".real" / ".bin" / "ffmpeg" / "ffmpeg.exe"))

    for candidate in candidates:
        path = Path(candidate).expanduser()
        if path.is_file():
            return str(path.resolve())
    return None


def run_command(command: list[str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def parse_duration(value: str) -> float | None:
    match = DURATION_RE.search(value)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def stream_summary(probe_text: str) -> dict[str, Any]:
    video_line = next(
        (line.strip() for line in probe_text.splitlines() if "Stream #" in line and "Video:" in line),
        None,
    )
    audio_line = next(
        (line.strip() for line in probe_text.splitlines() if "Stream #" in line and "Audio:" in line),
        None,
    )

    video: dict[str, Any] = {"present": video_line is not None}
    if video_line:
        codec_part = video_line.split("Video:", 1)[1].split(",", 1)[0].strip()
        video["codec"] = codec_part
        resolution = RESOLUTION_RE.search(video_line)
        if resolution:
            video["width"] = int(resolution.group(1))
            video["height"] = int(resolution.group(2))
        fps = FPS_RE.search(video_line)
        if fps:
            video["fps"] = float(fps.group(1))

    audio: dict[str, Any] = {"present": audio_line is not None}
    if audio_line:
        codec_part = audio_line.split("Audio:", 1)[1].split(",", 1)[0].strip()
        audio["codec"] = codec_part
        sample_rate = re.search(r"(\d{4,6})\s*Hz", audio_line)
        if sample_rate:
            audio["sample_rate_hz"] = int(sample_rate.group(1))
        audio["channels"] = "stereo" if "stereo" in audio_line.lower() else "mono" if "mono" in audio_line.lower() else None

    return {"video": video, "audio": audio}


def probe_video(ffmpeg: str, source: Path) -> tuple[dict[str, Any], str, str | None]:
    result = run_command([ffmpeg, "-hide_banner", "-i", str(source)], timeout=120)
    probe_text = result.stderr
    streams = stream_summary(probe_text)
    metadata: dict[str, Any] = {
        "duration_seconds": parse_duration(probe_text),
        "streams": streams,
        "probe_exit_code": result.returncode,
    }
    if not streams["video"]["present"]:
        return metadata, probe_text, "no video stream was detected"
    return metadata, probe_text, None


def decode_check(ffmpeg: str, source: Path) -> tuple[bool, str]:
    result = run_command(
        [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-t",
            "1",
            "-f",
            "null",
            "-",
        ],
        timeout=120,
    )
    return result.returncode == 0, result.stderr.strip()


def extract_audio(ffmpeg: str, source: Path, output: Path) -> tuple[Path | None, str | None]:
    result = run_command(
        [
            ffmpeg,
            "-nostdin",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-map",
            "0:a:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(output),
        ],
        timeout=600,
    )
    if result.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
        return None, result.stderr.strip() or "audio extraction failed"
    return output, None


def timestamps(duration: float | None, count: int) -> list[float]:
    if count <= 0:
        return []
    if duration is None or duration <= 0:
        return [0.0]
    if count == 1:
        return [0.0]
    # Avoid the container's final timestamp, which can be present in metadata
    # but not decodable as a complete video frame.
    end = max(0.0, duration - 0.75)
    values = [end * index / (count - 1) for index in range(count)]
    unique: list[float] = []
    for value in values:
        rounded = round(value, 3)
        if not unique or rounded != unique[-1]:
            unique.append(rounded)
    return unique


def time_label(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 60:02d}m{total % 60:02d}s"


def extract_frames(
    ffmpeg: str,
    source: Path,
    output_dir: Path,
    duration: float | None,
    count: int,
    width: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    frames: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, second in enumerate(timestamps(duration, count), start=1):
        frame_path = output_dir / f"frame-{index:02d}-{time_label(second)}.jpg"
        result = run_command(
            [
                ffmpeg,
                "-nostdin",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{second:.3f}",
                "-i",
                str(source),
                "-frames:v",
                "1",
                "-vf",
                f"scale={width}:-2",
                "-q:v",
                "3",
                str(frame_path),
            ],
            timeout=120,
        )
        if result.returncode != 0 or not frame_path.is_file() or frame_path.stat().st_size == 0:
            errors.append(f"frame at {second:.3f}s: {result.stderr.strip() or 'extraction failed'}")
            continue
        frames.append({"path": str(frame_path.resolve()), "timestamp_seconds": second})
    return frames, errors


def wave_summary(path: Path) -> dict[str, Any]:
    with wave.open(str(path), "rb") as handle:
        frames = handle.getnframes()
        rate = handle.getframerate()
        return {
            "path": str(path.resolve()),
            "channels": handle.getnchannels(),
            "sample_rate_hz": rate,
            "sample_width_bytes": handle.getsampwidth(),
            "frames": frames,
            "duration_seconds": round(frames / rate, 3) if rate else None,
        }


def container_signature(source: Path) -> str:
    with source.open("rb") as handle:
        header = handle.read(64 * 1024)
    if b"ftyp" in header:
        return "iso-bmff/ftyp"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "ebml"
    return "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify a local video and prepare audio, keyframes, and a JSON manifest."
    )
    parser.add_argument("video", help="Local video path; resolve remote interview links before calling this script.")
    parser.add_argument("--output-dir", required=True, help="Directory for generated artifacts and manifest.json.")
    parser.add_argument("--frames", type=int, default=6, help="Representative frame count (default: 6).")
    parser.add_argument("--frame-width", type=int, default=640, help="Maximum frame width (default: 640).")
    parser.add_argument("--ffmpeg", help="Explicit ffmpeg executable; otherwise discover VIDEO_FFMPEG/FFMPEG/PATH.")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    source = Path(args.video).expanduser()
    if not source.is_file():
        return command_error(f"video file does not exist: {source}", "INPUT_NOT_FOUND")
    source = source.resolve()
    if source.stat().st_size < 1024:
        return command_error("video file is unexpectedly small", "INPUT_TOO_SMALL")
    if args.frames < 1 or args.frames > 24:
        return command_error("--frames must be between 1 and 24", "INVALID_FRAMES")
    if args.frame_width < 160 or args.frame_width > 1920:
        return command_error("--frame-width must be between 160 and 1920", "INVALID_FRAME_WIDTH")

    ffmpeg = find_ffmpeg(args.ffmpeg)
    if not ffmpeg:
        return command_error(
            "ffmpeg was not found; set VIDEO_FFMPEG or pass --ffmpeg", "FFMPEG_NOT_FOUND"
        )

    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    errors: list[str] = []

    metadata, probe_text, probe_error = probe_video(ffmpeg, source)
    if probe_error:
        return command_error(probe_error, "INVALID_VIDEO")

    decoded, decode_error = decode_check(ffmpeg, source)
    if not decoded:
        errors.append(f"decode check failed: {decode_error or 'unknown decode error'}")

    has_audio = bool(metadata["streams"]["audio"]["present"])
    audio_info: dict[str, Any] | None = None
    if has_audio:
        audio_path, audio_error = extract_audio(ffmpeg, source, output_dir / "audio-16k-mono.wav")
        if audio_path:
            audio_info = wave_summary(audio_path)
        else:
            warnings.append(f"audio extraction failed: {audio_error}")
    else:
        warnings.append("no audio stream was detected; pronunciation and real fluency cannot be assessed from this file")

    frames, frame_errors = extract_frames(
        ffmpeg,
        source,
        output_dir,
        metadata.get("duration_seconds"),
        args.frames,
        args.frame_width,
    )
    warnings.extend(frame_errors)
    if not frames:
        errors.append("no representative video frame could be extracted")

    suffix = source.suffix.lower()
    if suffix in {".mp4", ".m4v", ".mov"}:
        guessed_mime = mimetypes.guess_type(source.name)[0] or "video/mp4"
    else:
        guessed_mime = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "ok": not errors,
        "source": {
            "path": str(source),
            "file_name": source.name,
            "suffix": suffix,
            "mime_type": guessed_mime,
            "size_bytes": source.stat().st_size,
            "sha256": sha256_file(source),
            "container_signature": container_signature(source),
        },
        "media": metadata,
        "verification": {
            "ffmpeg": ffmpeg,
            "decoded_first_second": decoded,
            "audio_available": audio_info is not None,
            "frames_extracted": len(frames),
        },
        "model_attachment": {
            "status": "prepared_not_sent",
            "mime_type": guessed_mime,
            "source_path": str(source),
            "sent_to_model": False,
            "note": "This local script never calls a model API. A Pi/runtime video adapter must attach the source file and confirm acceptance.",
        },
        "derived_media": {
            "audio_wav": audio_info,
            "frames": frames,
        },
        "warnings": warnings,
        "errors": errors,
    }
    manifest_path = output_dir / "manifest.json"
    manifest["manifest_path"] = str(manifest_path.resolve())
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Keep stdout machine-readable; the full ffmpeg probe is intentionally not
    # copied into the manifest because it can be very noisy.
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0 if manifest["ok"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(command_error(f"ffmpeg timed out after {exc.timeout}s", "FFMPEG_TIMEOUT"))
    except KeyboardInterrupt:
        raise SystemExit(command_error("cancelled", "CANCELLED"))
