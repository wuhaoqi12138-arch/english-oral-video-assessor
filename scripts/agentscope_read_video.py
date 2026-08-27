"""AgentScope adapter for native original-video handoff.

The adapter returns an AgentScope DataBlock instead of calling a model.
The host's already configured model and formatter remain responsible for the
provider request.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, List

try:
    from .read_video_block import VideoBlockError, build_video_block
except ImportError:
    from read_video_block import VideoBlockError, build_video_block

try:
    from agentscope.message import (
        Base64Source,
        DataBlock,
        TextBlock,
        ToolResultState,
    )
    from agentscope.permission import (
        PermissionBehavior,
        PermissionContext,
        PermissionDecision,
    )
    from agentscope.tool import ToolBase, ToolChunk
except ImportError as exc:
    raise ImportError(
        "The AgentScope adapter requires AgentScope to be installed in the "
        "host runtime. Use read_video_block.py for the runtime-neutral "
        "contract, or install/register this adapter inside AgentScope.",
    ) from exc


class ReadVideo(ToolBase):
    """Return an original local video as an AgentScope DataBlock."""

    name: str = "read_video"
    description: str = (
        "Reads an original local video and returns it as a native multimodal "
        "video block for the host's already configured video-capable model. "
        "Pass an absolute local file path. Do not use this tool for frames, "
        "audio-only files, or text descriptions."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": (
                    "Absolute path to the original local video file."
                ),
            },
        },
        "required": ["file_path"],
        "additionalProperties": False,
    }
    is_concurrency_safe: bool = True
    is_read_only: bool = True
    is_external_tool: bool = False
    is_state_injected: bool = False

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context: PermissionContext,
    ) -> PermissionDecision:
        """Use the host permission engine for this read-only operation."""
        return PermissionDecision(
            behavior=PermissionBehavior.PASSTHROUGH,
            message="Reading the original video is read-only.",
        )

    async def call(self, file_path: str) -> ToolChunk:
        """Validate the file and return one native video data block."""
        try:
            payload = build_video_block(file_path)
        except VideoBlockError as error:
            return ToolChunk(
                content=[TextBlock(text=f"{error.code}: {error.message}")],
                state=ToolResultState.ERROR,
                is_last=True,
            )

        block_payload = payload["video_block"]
        source_payload = block_payload["source"]
        try:
            raw_video = Path(payload["video"]["path"]).read_bytes()
        except OSError as exc:
            return ToolChunk(
                content=[
                    TextBlock(
                        text=f"video_read_error: cannot read original video: {exc}",
                    ),
                ],
                state=ToolResultState.ERROR,
                is_last=True,
            )

        video_block = DataBlock(
            source=Base64Source(
                data=base64.b64encode(raw_video).decode("ascii"),
                media_type=source_payload["media_type"],
            ),
            name=block_payload["name"],
        )
        return ToolChunk(
            content=[
                TextBlock(
                    text=(
                        "The complete original video is ready as a native "
                        "multimodal video block. The host model must receive "
                        "the block, not only this path."
                    ),
                ),
                video_block,
            ],
            state=ToolResultState.RUNNING,
            is_last=True,
            metadata={
                "video_handoff": {
                    "status": "native_block_ready",
                    "original_file": True,
                    "media_type": source_payload["media_type"],
                    "source_type": "base64",
                    "bytes_embedded": len(raw_video),
                    "model_configuration_owned_by_host": True,
                },
            },
        )


async def register_read_video_tool(toolkit: Any) -> ReadVideo:
    """Register the adapter in an existing AgentScope Toolkit once."""
    tool = ReadVideo()
    await toolkit.add_tool(tool)
    return tool


__all__: List[str] = ["ReadVideo", "register_read_video_tool"]
