# 视频模型直传契约

本 Skill 的脚本输出是 JSON。它描述两件不同的事实：

1. 本地或远程视频是否准备成功。
2. 原始视频是否真正进入了视频模型请求，并且模型是否返回了结果。

## 成功条件

只有同时满足下列条件，智能体才可以使用模型结果做口语评价：

```json
{
  "ok": true,
  "video_sent": true,
  "transport": {
    "input_type": "video_url",
    "model_response_received": true
  },
  "model_response": {
    "text": "非空"
  }
}
```

`video_sent=true` 表示接口已成功接受包含 `video_url` 的请求；`model_response.text` 是视频模型返回给智能体的可读结果。脚本不会把路径存在、文件下载完成或 dry-run 误记为发送成功。

## 传输方式

| `transport.mode` | 含义 |
|---|---|
| `inline_data_url` | 原始视频直接编码为 Base64 Data URL，放进 `video_url.url` |
| `temporary_oss` | 原始视频先上传到百炼临时 OSS，再把 `oss://` 地址放进 `video_url.url` |
| `remote_url` | 已有公网视频 URL 或百炼 `oss://` URL，直接作为 `video_url.url` |

无论是哪种方式，模型输入类型都必须是 `video_url`。本契约不接受“只生成帧”“只提取音频”作为成功替代。

## 输入记录

本地视频成功时，`video` 至少包含：

- `kind=local_file`
- 绝对路径 `path`
- `mime_type`
- `size_bytes`
- `sha256`

远程视频只记录来源类型，不在普通输出中打印临时 OSS 地址，避免把可访问资源链接扩散到日志。

## 失败记录

失败时必须保留：

```json
{
  "ok": false,
  "video_sent": false,
  "error": {
    "code": "missing_api_key",
    "message": "可执行的原因"
  }
}
```

常见错误代码：

- `video_not_found`：本地视频不存在。
- `unsupported_video_type`：扩展名不是脚本支持的视频格式。
- `missing_api_key`：没有配置 `DASHSCOPE_API_KEY`。
- `inline_video_too_large`：指定了 inline，但 Base64 Data URL 超过接口限制。
- `invalid_upload_policy`：临时上传凭证不完整。
- `provider_http_error`：上传或调用模型接口返回 4xx/5xx。
- `empty_model_response`：接口成功但没有可读的模型文本。

任何失败都不能继续给出依赖视频真实画面、音频、发音或停顿的评分。
