#!/usr/bin/env python3
"""Send an original local video to a video-capable DashScope model.

This script is intentionally a model bridge, not a media-analysis fallback:
the original video is placed in the model request as ``video_url``. Small
files use a Base64 Data URL. Larger files use DashScope's temporary OSS upload
flow, then the model receives the resulting ``oss://`` video reference.

Only the model's returned text is printed; the video bytes and API key are
never printed.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import re
import secrets
import sys
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


DEFAULT_MODEL = "qwen3.5-omni-plus"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_UPLOAD_BASE_URL = "https://dashscope.aliyuncs.com"
DEFAULT_PROMPT = (
    "请直接观看并听取这个视频，评估其中英语口语表现。请结合画面、原始音频、"
    "说话内容和时间戳给出客观证据；不要把不存在的内容补写出来。"
)
BASE64_DATA_URI_LIMIT = 10 * 1024 * 1024
UPLOAD_CHUNK_SIZE = 1024 * 1024

VIDEO_MIME_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".flv": "video/x-flv",
    ".wmv": "video/x-ms-wmv",
    ".webm": "video/webm",
    ".ts": "video/mp2t",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
}


class VideoBridgeError(RuntimeError):
    """An expected, user-actionable bridge failure."""

    def __init__(self, message: str, *, code: str = "video_bridge_error"):
        super().__init__(message)
        self.code = code


def _redact(value: str) -> str:
    """Remove obvious API-key-shaped values from provider errors."""

    return re.sub(r"(?i)sk-[A-Za-z0-9._-]+", "sk-***", value)


def _json_loads(raw: bytes, *, context: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VideoBridgeError(
            f"{context}返回的不是有效 JSON。",
            code="invalid_provider_response",
        ) from exc
    if not isinstance(value, dict):
        raise VideoBridgeError(
            f"{context}返回的 JSON 不是对象。",
            code="invalid_provider_response",
        )
    return value


def _provider_error(status: int, raw: bytes, *, stage: str) -> VideoBridgeError:
    detail = _redact(raw.decode("utf-8", errors="replace").strip())
    if len(detail) > 1200:
        detail = detail[:1200] + "..."
    suffix = f"；服务端信息：{detail}" if detail else ""
    return VideoBridgeError(
        f"{stage}失败（HTTP {status}）{suffix}",
        code="provider_http_error",
    )


def _request_json(
    request: Request,
    *,
    timeout: float,
    stage: str,
) -> tuple[int, dict[str, Any]]:
    try:
        with urlopen(request, timeout=timeout) as response:
            status = int(response.status)
            raw = response.read()
    except HTTPError as exc:
        raise _provider_error(exc.code, exc.read(), stage=stage) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise VideoBridgeError(
            f"{stage}时网络连接失败：{_redact(str(exc))}",
            code="network_error",
        ) from exc

    if not 200 <= status < 300:
        raise _provider_error(status, raw, stage=stage)
    return status, _json_loads(raw, context=stage)


def _mime_type_for_path(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in VIDEO_MIME_TYPES:
        return VIDEO_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed and guessed.startswith("video/"):
        return guessed
    raise VideoBridgeError(
        f"不支持的视频扩展名：{path.suffix or '(没有扩展名)'}。",
        code="unsupported_video_type",
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(UPLOAD_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_prompt(args: argparse.Namespace) -> str:
    if args.prompt_file:
        try:
            prompt = Path(args.prompt_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise VideoBridgeError(
                f"读取提示词文件失败：{exc}",
                code="prompt_file_error",
            ) from exc
    else:
        prompt = args.prompt or DEFAULT_PROMPT
    prompt = prompt.strip()
    if not prompt:
        raise VideoBridgeError("提示词不能为空。", code="empty_prompt")
    return prompt


def _parse_local_video(value: str) -> tuple[Path, str, dict[str, Any]]:
    path = Path(value).expanduser()
    try:
        path = path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise VideoBridgeError(
            f"视频文件不存在：{value}", code="video_not_found"
        ) from exc
    except OSError as exc:
        raise VideoBridgeError(
            f"无法访问视频文件：{value}（{exc}）", code="video_not_readable"
        ) from exc

    if not path.is_file():
        raise VideoBridgeError(
            f"视频路径不是文件：{path}", code="video_not_file"
        )
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise VideoBridgeError(
            f"无法读取视频文件大小：{path}", code="video_not_readable"
        ) from exc
    if size <= 0:
        raise VideoBridgeError("视频文件为空。", code="empty_video")

    mime_type = _mime_type_for_path(path)
    metadata = {
        "kind": "local_file",
        "path": str(path),
        "mime_type": mime_type,
        "size_bytes": size,
        "sha256": _sha256_file(path),
    }
    return path, mime_type, metadata


def _looks_like_url(value: str) -> bool:
    scheme = urlsplit(value).scheme.lower()
    return scheme in {"http", "https", "oss"}


def _base64_data_uri(path: Path, mime_type: str) -> str:
    try:
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError as exc:
        raise VideoBridgeError(
            f"读取视频内容失败：{path}", code="video_not_readable"
        ) from exc
    data_uri = f"data:{mime_type};base64,{encoded}"
    if len(data_uri.encode("utf-8")) >= BASE64_DATA_URI_LIMIT:
        raise VideoBridgeError(
            "视频的 Base64 Data URL 已达到百炼接口的单项大小限制；"
            "请使用临时 OSS 上传路径。",
            code="inline_video_too_large",
        )
    return data_uri


def _estimated_data_uri_bytes(size_bytes: int, mime_type: str) -> int:
    """Estimate the exact Base64 Data URL size without reading the file."""

    encoded_size = ((size_bytes + 2) // 3) * 4
    return len(f"data:{mime_type};base64,") + encoded_size


def _connection_for(url: str, timeout: float):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise VideoBridgeError(
            f"接口地址无效：{url}", code="invalid_endpoint"
        )
    if parsed.scheme == "https":
        return HTTPSConnection(parsed.netloc, timeout=timeout), parsed
    return HTTPConnection(parsed.netloc, timeout=timeout), parsed


def _multipart_field(
    boundary: str,
    name: str,
    value: str,
) -> bytes:
    safe_name = name.replace('"', "")
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{safe_name}"\r\n\r\n'
        f"{value}\r\n"
    ).encode("utf-8")


def _multipart_file_header(
    boundary: str,
    field_name: str,
    file_name: str,
    mime_type: str,
) -> bytes:
    safe_field = field_name.replace('"', "")
    safe_file = file_name.replace('"', "").replace("\r", "").replace("\n", "")
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{safe_field}"; '
        f'filename="{safe_file}"\r\n'
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8")


def _upload_to_temporary_oss(
    *,
    api_key: str,
    model: str,
    path: Path,
    mime_type: str,
    upload_base_url: str,
    timeout: float,
) -> str:
    policy_url = (
        upload_base_url.rstrip("/") + "/api/v1/uploads?"
        + urlencode({"action": "getPolicy", "model": model})
    )
    policy_request = Request(
        policy_url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
        method="GET",
    )
    _, policy_response = _request_json(
        policy_request,
        timeout=timeout,
        stage="获取百炼临时上传凭证",
    )
    policy = policy_response.get("data")
    if not isinstance(policy, dict):
        raise VideoBridgeError(
            "百炼临时上传凭证响应缺少 data。",
            code="invalid_upload_policy",
        )

    required = (
        "upload_host",
        "upload_dir",
        "oss_access_key_id",
        "signature",
        "policy",
    )
    missing = [key for key in required if not policy.get(key)]
    if missing:
        raise VideoBridgeError(
            "百炼临时上传凭证缺少字段：" + ", ".join(missing),
            code="invalid_upload_policy",
        )

    key = f"{str(policy['upload_dir']).rstrip('/')}/{path.name}"
    fields = {
        "OSSAccessKeyId": str(policy["oss_access_key_id"]),
        "Signature": str(policy["signature"]),
        "policy": str(policy["policy"]),
        "key": key,
        "success_action_status": "200",
    }
    if policy.get("x_oss_object_acl") is not None:
        fields["x-oss-object-acl"] = str(policy["x_oss_object_acl"])
    if policy.get("x_oss_forbid_overwrite") is not None:
        fields["x-oss-forbid-overwrite"] = str(
            policy["x_oss_forbid_overwrite"]
        )

    boundary = "----CodexVideoBridge" + secrets.token_hex(12)
    field_parts = [
        _multipart_field(boundary, name, value)
        for name, value in fields.items()
    ]
    file_header = _multipart_file_header(
        boundary,
        "file",
        path.name,
        mime_type,
    )
    ending = f"\r\n--{boundary}--\r\n".encode("ascii")
    content_length = (
        sum(len(part) for part in field_parts)
        + len(file_header)
        + path.stat().st_size
        + len(ending)
    )

    connection, parsed = _connection_for(str(policy["upload_host"]), timeout)
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    try:
        connection.putrequest("POST", target)
        connection.putheader(
            "Content-Type",
            f"multipart/form-data; boundary={boundary}",
        )
        connection.putheader("Content-Length", str(content_length))
        connection.putheader("User-Agent", "english-oral-video-assessment/2")
        connection.endheaders()
        for part in field_parts:
            connection.send(part)
        connection.send(file_header)
        with path.open("rb") as handle:
            for chunk in iter(
                lambda: handle.read(UPLOAD_CHUNK_SIZE),
                b"",
            ):
                connection.send(chunk)
        connection.send(ending)
        response = connection.getresponse()
        response_body = response.read()
        status = int(response.status)
    except (TimeoutError, OSError) as exc:
        raise VideoBridgeError(
            f"上传原始视频到百炼临时存储失败：{_redact(str(exc))}",
            code="upload_network_error",
        ) from exc
    finally:
        connection.close()

    if not 200 <= status < 300:
        raise _provider_error(status, response_body, stage="上传原始视频")
    return "oss://" + key


def _normalise_base_url(value: str) -> str:
    base = value.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for item in content:
            if isinstance(item, str):
                pieces.append(item)
            elif isinstance(item, dict):
                for key in ("text", "content", "value"):
                    if isinstance(item.get(key), str):
                        pieces.append(item[key])
                        break
        return "".join(pieces)
    return ""


def _extract_choice_text(choice: Any) -> str:
    if not isinstance(choice, dict):
        return ""
    delta = choice.get("delta")
    if isinstance(delta, dict):
        text = _content_text(delta.get("content"))
        if text:
            return text
        text = _content_text(delta.get("text"))
        if text:
            return text
    message = choice.get("message")
    if isinstance(message, dict):
        text = _content_text(message.get("content"))
        if text:
            return text
    return _content_text(choice.get("text"))


def _parse_model_response(raw: bytes) -> dict[str, Any]:
    """Parse either DashScope SSE or a regular OpenAI-compatible JSON body."""

    decoded = raw.decode("utf-8", errors="replace")
    text_parts: list[str] = []
    response_id: str | None = None
    usage: Any = None
    finish_reason: str | None = None
    response_model: str | None = None
    saw_sse = False

    for line in decoded.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        saw_sse = True
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        response_id = response_id or event.get("id")
        response_model = response_model or event.get("model")
        if event.get("usage") is not None:
            usage = event["usage"]
        choices = event.get("choices")
        if isinstance(choices, list) and choices:
            text_parts.append(_extract_choice_text(choices[0]))
            if isinstance(choices[0], dict):
                finish_reason = finish_reason or choices[0].get(
                    "finish_reason"
                )

    if saw_sse:
        return {
            "text": "".join(text_parts),
            "id": response_id,
            "model": response_model,
            "usage": usage,
            "finish_reason": finish_reason,
            "format": "sse",
        }

    value = _json_loads(raw, context="模型")
    response_id = value.get("id")
    response_model = value.get("model")
    usage = value.get("usage")
    choices = value.get("choices")
    text = ""
    if isinstance(choices, list) and choices:
        text = _extract_choice_text(choices[0])
        if isinstance(choices[0], dict):
            finish_reason = choices[0].get("finish_reason")
    if not text and isinstance(value.get("output"), dict):
        output = value["output"]
        text = _content_text(output.get("text"))
        output_choices = output.get("choices")
        if not text and isinstance(output_choices, list) and output_choices:
            text = _extract_choice_text(output_choices[0])
    return {
        "text": text,
        "id": response_id,
        "model": response_model,
        "usage": usage,
        "finish_reason": finish_reason,
        "format": "json",
    }


def _call_model(
    *,
    api_key: str,
    model: str,
    prompt: str,
    video_url: str,
    base_url: str,
    timeout: float,
    fps: float | None,
    oss_reference: bool,
) -> tuple[int, dict[str, Any]]:
    video_url_value: dict[str, Any] = {"url": video_url}
    if fps is not None:
        video_url_value["fps"] = fps
    content: list[dict[str, Any]] = [
        {
            "type": "video_url",
            "video_url": video_url_value,
        },
        {"type": "text", "text": prompt},
    ]
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "stream": True,
        "stream_options": {"include_usage": True},
        "modalities": ["text"],
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "english-oral-video-assessment/2",
    }
    if oss_reference:
        headers["X-DashScope-OssResourceResolve"] = "enable"
    request = Request(
        _normalise_base_url(base_url),
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            status = int(response.status)
            raw = response.read()
    except HTTPError as exc:
        raise _provider_error(exc.code, exc.read(), stage="调用视频模型") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise VideoBridgeError(
            f"调用视频模型时网络连接失败：{_redact(str(exc))}",
            code="network_error",
        ) from exc
    if not 200 <= status < 300:
        raise _provider_error(status, raw, stage="调用视频模型")
    return status, _parse_model_response(raw)


def _build_video_reference(
    *,
    video_arg: str,
    api_key: str | None,
    model: str,
    upload_base_url: str,
    timeout: float,
    transport: str,
) -> tuple[str, dict[str, Any], bool]:
    if _looks_like_url(video_arg):
        scheme = urlsplit(video_arg).scheme.lower()
        return (
            video_arg,
            {
                "kind": "remote_url",
                "url_kind": scheme,
                "mime_type": "video/*",
            },
            scheme == "oss",
        )

    path, mime_type, metadata = _parse_local_video(video_arg)
    if transport not in {"auto", "inline", "upload"}:
        raise VideoBridgeError(
            f"未知传输方式：{transport}", code="invalid_transport"
        )
    estimated_data_uri_bytes = _estimated_data_uri_bytes(
        path.stat().st_size,
        mime_type,
    )
    can_inline = estimated_data_uri_bytes < BASE64_DATA_URI_LIMIT
    if transport == "inline" and not can_inline:
        raise VideoBridgeError(
            "该视频太大，不能走 Base64；请使用 --transport upload。",
            code="inline_video_too_large",
        )

    if (transport == "inline" or (transport == "auto" and can_inline)):
        return _base64_data_uri(path, mime_type), metadata, False

    if not api_key:
        raise VideoBridgeError(
            "大视频需要先上传到百炼临时存储，但未设置 DASHSCOPE_API_KEY。",
            code="missing_api_key",
        )
    oss_url = _upload_to_temporary_oss(
        api_key=api_key,
        model=model,
        path=path,
        mime_type=mime_type,
        upload_base_url=upload_base_url,
        timeout=timeout,
    )
    return oss_url, metadata, True


def _result_error(error: VideoBridgeError) -> dict[str, Any]:
    return {
        "ok": False,
        "video_sent": False,
        "error": {
            "code": error.code,
            "message": _redact(str(error)),
        },
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把原始视频直接发送给支持视频理解的 DashScope 模型。"
    )
    parser.add_argument(
        "video",
        help="本地视频绝对/相对路径，或公网 https:// / oss:// 视频地址。",
    )
    parser.add_argument(
        "--prompt",
        help="发送给视频模型的任务提示词。",
    )
    parser.add_argument(
        "--prompt-file",
        help="UTF-8 提示词文件路径，与 --prompt 二选一。",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("VIDEO_MODEL_NAME", DEFAULT_MODEL),
        help=f"模型名称，默认 {DEFAULT_MODEL}。",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("DASHSCOPE_BASE_URL", DEFAULT_BASE_URL),
        help="百炼 OpenAI 兼容 base URL，也可用 DASHSCOPE_BASE_URL。",
    )
    parser.add_argument(
        "--upload-base-url",
        default=os.environ.get(
            "DASHSCOPE_UPLOAD_BASE_URL", DEFAULT_UPLOAD_BASE_URL
        ),
        help="临时文件上传 API 地址，也可用 DASHSCOPE_UPLOAD_BASE_URL。",
    )
    parser.add_argument(
        "--transport",
        choices=("auto", "inline", "upload"),
        default="auto",
        help="本地文件传输方式；auto 小文件内联，大文件临时 OSS 上传。",
    )
    parser.add_argument(
        "--fps",
        type=float,
        help="可选的视频理解抽取频率，范围 0.1—10；由模型服务处理。",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=900,
        help="单次网络操作超时秒数，默认 900。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只检查输入并展示传输路线，不调用上传或模型接口。",
    )
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    args = _parser().parse_args(argv)
    try:
        if args.prompt and args.prompt_file:
            raise VideoBridgeError(
                "--prompt 和 --prompt-file 只能使用一个。",
                code="conflicting_prompt_args",
            )
        if args.fps is not None and not 0.1 <= args.fps <= 10:
            raise VideoBridgeError(
                "--fps 必须在 0.1 到 10 之间。",
                code="invalid_fps",
            )
        prompt = _read_prompt(args)
        api_key = os.environ.get("DASHSCOPE_API_KEY")
        if not api_key and not args.dry_run:
            raise VideoBridgeError(
                "未设置 DASHSCOPE_API_KEY；脚本不会假装视频已经发给模型。",
                code="missing_api_key",
            )

        if _looks_like_url(args.video):
            video_reference, video_metadata, oss_reference = (
                _build_video_reference(
                    video_arg=args.video,
                    api_key=api_key,
                    model=args.model,
                    upload_base_url=args.upload_base_url,
                    timeout=args.timeout,
                    transport=args.transport,
                )
            )
            selected_transport = "remote_url"
        else:
            path, mime_type, video_metadata = _parse_local_video(args.video)
            estimated_data_uri_bytes = _estimated_data_uri_bytes(
                path.stat().st_size,
                mime_type,
            )
            can_inline = estimated_data_uri_bytes < BASE64_DATA_URI_LIMIT
            if args.transport == "inline" or (
                args.transport == "auto" and can_inline
            ):
                selected_transport = "inline_data_url"
            else:
                selected_transport = "temporary_oss"
            if args.dry_run:
                video_reference = "<not generated in dry-run>"
                oss_reference = selected_transport == "temporary_oss"
            else:
                video_reference, video_metadata, oss_reference = (
                    _build_video_reference(
                        video_arg=args.video,
                        api_key=api_key,
                        model=args.model,
                        upload_base_url=args.upload_base_url,
                        timeout=args.timeout,
                        transport=args.transport,
                    )
                )

        if args.dry_run:
            result = {
                "ok": True,
                "dry_run": True,
                "video_sent": False,
                "provider": "dashscope",
                "model": args.model,
                "video": video_metadata,
                "request": {
                    "content_type": "video_url",
                    "transport": selected_transport,
                    "prompt_chars": len(prompt),
                    "fps": args.fps,
                },
                "notice": "dry-run 未调用接口，不能证明模型已收到视频。",
            }
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        status, model_response = _call_model(
            api_key=api_key or "",
            model=args.model,
            prompt=prompt,
            video_url=video_reference,
            base_url=args.base_url,
            timeout=args.timeout,
            fps=args.fps,
            oss_reference=oss_reference,
        )
        response_text = str(model_response.get("text") or "").strip()
        if not response_text:
            raise VideoBridgeError(
                "视频模型接口返回成功，但没有返回文本结果。",
                code="empty_model_response",
            )
        result = {
            "ok": True,
            "video_sent": True,
            "provider": "dashscope",
            "model": args.model,
            "video": video_metadata,
            "transport": {
                "mode": selected_transport,
                "input_type": "video_url",
                "http_status": status,
                "model_response_received": True,
            },
            "model_response": {
                "text": response_text,
                "id": model_response.get("id"),
                "model": model_response.get("model") or args.model,
                "usage": model_response.get("usage"),
                "finish_reason": model_response.get("finish_reason"),
                "format": model_response.get("format"),
            },
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except VideoBridgeError as exc:
        print(json.dumps(_result_error(exc), ensure_ascii=False, indent=2))
        return 2
    except KeyboardInterrupt:
        print(
            json.dumps(
                _result_error(
                    VideoBridgeError(
                        "用户中止了视频发送。", code="cancelled"
                    )
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 130


if __name__ == "__main__":
    sys.exit(main())
