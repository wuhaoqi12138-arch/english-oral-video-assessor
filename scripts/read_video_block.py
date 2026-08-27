#!/usr/bin/env python3
"""Build the portable native-video handoff contract.

This script deliberately does not call a model provider. It validates a
local original video and emits a JSON representation that a host runtime can
turn into its own native multimodal data block.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from pathlib import Path
from typing import Any


VIDEO_MEDIA_TYPES: dict[str, str] = {
    ".avi": "video/x-msvideo",
    ".m4v": "video/x-m4v",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".webm": "video/webm",
    ".3gp": "video/3gpp",
}


class VideoBlockError(ValueError):
    """A stable, machine-readable local video validation error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _as_absolute_path(file_path: str | Path) -> Path:
    """Validate and normalize an absolute local path."""
    raw_path = Path(file_path)
    if not raw_path.is_absolute():
        raise VideoBlockError(
            "path_not_absolute",
            f"file_path must be an absolute path: {file_path}",
        )
    return raw_path.resolve()


def _media_type_for(path: Path) -> str:
    """Return a video MIME type supported by the portable contract."""
    extension = path.suffix.lower()
    media_type = VIDEO_MEDIA_TYPES.get(extension)
    if media_type is None:
        guessed, _ = mimetypes.guess_type(path.name)
        if guessed and guessed.startswith("video/"):
            media_type = guessed
    if media_type is None:
        raise VideoBlockError(
            "unsupported_video_type",
            f"Unsupported video extension: {path.suffix or '<none>'}",
        )
    return media_type


def build_video_block(file_path: str | Path) -> dict[str, Any]:
    """Validate a local original video and build the standard handoff JSON."""
    path = _as_absolute_path(file_path)

    if not path.exists():
        raise VideoBlockError(
            "video_not_found",
            f"Video file does not exist: {path}",
        )
    if path.is_dir():
        raise VideoBlockError(
            "path_is_directory",
            f"Path is a directory, not a video file: {path}",
        )

    media_type = _media_type_for(path)
    try:
        size_bytes = path.stat().st_size
    except OSError as exc:
        raise VideoBlockError(
            "video_stat_error",
            f"Cannot inspect video file: {exc}",
        ) from exc

    if size_bytes <= 0:
        raise VideoBlockError(
            "empty_video",
            f"Video file is empty: {path}",
        )

    video_block = {
        "type": "data",
        "source": {
            "type": "url",
            "url": path.as_uri(),
            "media_type": media_type,
        },
        "name": path.name,
    }
    return {
        "ok": True,
        "video": {
            "kind": "local_original_file",
            "path": str(path),
            "name": path.name,
            "media_type": media_type,
            "size_bytes": size_bytes,
        },
        "video_block": video_block,
        "handoff": {
            "status": "ready_for_native_multimodal_forward",
            "original_file": True,
            "must_preserve_block": True,
            "model_response_received": False,
        },
    }


def _error_payload(error: VideoBlockError) -> dict[str, Any]:
    """Return the stable error shape without exposing secrets."""
    return {
        "ok": False,
        "video_block": None,
        "handoff": {
            "status": "not_ready",
            "original_file": False,
            "must_preserve_block": True,
            "model_response_received": False,
        },
        "error": {
            "code": error.code,
            "message": error.message,
        },
    }


def main(argv: list[str] | None = None) -> int:
    """Run the portable contract checker."""
    parser = argparse.ArgumentParser(
        description=(
            "Validate a local original video and emit the portable "
            "native-video handoff contract. No model API is called."
        ),
    )
    parser.add_argument("file_path", help="Absolute path to the original video")
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Pretty-print the JSON output",
    )
    args = parser.parse_args(argv)

    try:
        payload = build_video_block(args.file_path)
        exit_code = 0
    except VideoBlockError as error:
        payload = _error_payload(error)
        exit_code = 2

    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2 if args.pretty else None,
        ),
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
