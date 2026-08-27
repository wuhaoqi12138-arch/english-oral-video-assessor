# 视频摄取清单契约

`scripts/video_reader.py` 生成的 `manifest.json` 是 Skill 与本地处理脚本之间的唯一状态记录。先读取清单，再决定原生视频输入或派生素材兜底。

## 关键字段

| 字段 | 含义 |
|---|---|
| `ok` | 本地视频是否通过基本验证和至少一帧抽取 |
| `source.path` | 已核验的本地视频绝对路径 |
| `source.mime_type` | 应发送给模型适配器的媒体类型，通常为 `video/mp4` |
| `source.sha256` | 用于确认分析对象未被替换 |
| `media.duration_seconds` | 视频时长；为空表示无法从媒体元数据确认 |
| `media.streams.video` | 视频流、编码、分辨率和帧率信息 |
| `media.streams.audio` | 音频流、编码、采样率和声道信息 |
| `verification.decoded_first_second` | 是否能正常解码视频开头 |
| `model_attachment.sent_to_model` | 是否由外部 Pi/模型适配器实际发送；本地脚本永远写为 `false` |
| `derived_media.audio_wav` | 16kHz、单声道、PCM WAV 的信息；没有音频时为 `null` |
| `derived_media.frames` | 代表性帧的绝对路径和时间戳 |
| `warnings` | 不阻断视频使用但会降低证据完整性的情况 |
| `errors` | 阻断本次视频摄取的情况 |

## 状态规则

- `ok=true` 只表示本地媒体可读，不表示模型已经收到视频。
- 只有 Pi/模型适配器确认接受视频附件后，才可把 `model_attachment.sent_to_model` 更新为 `true`；不得由 Skill 猜测或手工填充。
- `audio_wav=null` 时不得评价真实发音。只有转写而没有可听音频时，发音、真实语速和停顿只能标记为证据不足或未评分。
- 关键帧用于确认说话人、画面完整性和多人重叠等可观察事实，不把外貌、背景或肢体风格换算成口语分数。
