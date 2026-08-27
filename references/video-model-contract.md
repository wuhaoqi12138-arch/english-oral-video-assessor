# 宿主智能体视频输入契约

## 1. 目标

本 Skill 的职责是把一个本地原始视频交给**宿主智能体已经配置好的视频模型**。它不是模型客户端，不保存也不读取模型名、接口地址、API Key 或上传凭证。

整个链路必须是：

    本地视频文件
      → read_video 工具
      → 原生多模态 DataBlock
      → 宿主格式化器
      → provider-native 视频字段（例如 video_url）
      → 宿主已有的视频模型

## 2. 标准工具结果

统一工具名建议为 read_video，输入为一个本地视频绝对路径：

    {
      "file_path": "C:/videos/candidate.mp4"
    }

工具必须返回一个原生视频数据块，不能只返回文件路径文字：

    {
      "type": "data",
      "source": {
        "type": "url",
        "url": "file:///C:/videos/candidate.mp4",
        "media_type": "video/mp4"
      },
      "name": "candidate.mp4"
    }

字段要求：

| 字段 | 要求 |
| --- | --- |
| type | 必须是 data，表示二进制多模态数据 |
| source.type | 可以是 url；本地适配器使用 file:// URI |
| source.url | 指向原始视频文件，不能指向抽取帧或 WAV |
| source.media_type | 必须是 video/*，例如 video/mp4 |
| name | 原始文件名，可选但建议保留 |

宿主也可以把 source 转成 base64，但必须对应**完整原始视频**，不能是帧或音频片段。

## 3. 标准 JSON 检查器

在没有特定运行时适配器时，可运行：

    python "<skill-dir>/scripts/read_video_block.py" "<视频绝对路径>"

该脚本只做本地路径、扩展名、大小和标准数据块检查，并输出 JSON。它不访问任何模型服务。其成功含义是“视频块已准备好”，不是“模型已收到”。

示例成功输出：

    {
      "ok": true,
      "video_block": {
        "type": "data",
        "source": {
          "type": "url",
          "url": "file:///C:/videos/candidate.mp4",
          "media_type": "video/mp4"
        },
        "name": "candidate.mp4"
      },
      "handoff": {
        "status": "ready_for_native_multimodal_forward",
        "original_file": true,
        "must_preserve_block": true
      }
    }

如果运行时只能把这个 JSON 当作文本消息，那么它仍然不能读视频；必须使用运行时原生 DataBlock/多模态结果接口。

## 4. 宿主运行时责任

宿主在接到 DataBlock 后必须：

1. 保留对象类型和 video/* MIME 类型；
2. 将本地 file:// 引用读取、编码或上传为 provider 能访问的输入；
3. 把它放进下一次模型请求的多模态内容中；
4. 保留实际请求或模型事件作为“已转发”证据；
5. 将模型返回结果交回当前智能体。

以下情况均不能算成功：

- 只把路径写进提示词；
- 只返回文件名、大小或哈希；
- 只生成图片帧、音频或文字转写；
- 工具结果被字符串化后没有恢复成多模态块；
- 当前模型不接受视频；
- 没有模型返回结果。

## 5. AgentScope 映射

本 Skill 的 scripts/agentscope_read_video.py 提供 ReadVideo(ToolBase)。为兼容 Windows 本地路径，它把完整原始文件嵌入 Base64Source 后返回：

    DataBlock(
        source=Base64Source(
            data="完整原始 MP4 的 Base64",
            media_type="video/mp4",
        ),
        name="candidate.mp4",
    )

这里的 Base64 是完整原始 MP4，不是抽取帧或音频。将它放入 AgentScope 的 Toolkit 后，AgentScope 的 DashScope formatter 会把它转换为原始视频的 video_url 数据输入。该过程复用宿主已经创建的模型对象和凭证；适配器本身不接触模型参数。

## 6. 状态与证据

建议宿主分别记录下面三个状态，不能合并成一个模糊的“成功”：

    {
      "video_block_created": true,
      "video_forwarded_to_model": true,
      "model_response_received": true
    }

只有三个状态都为 true 时，才允许使用视频画面、原始音频、发音和停顿证据进行口语评分。

## 7. 错误代码

| 错误代码 | 含义 |
| --- | --- |
| path_not_absolute | 输入路径不是绝对路径 |
| video_not_found | 本地文件不存在 |
| path_is_directory | 输入是目录 |
| empty_video | 文件大小为 0 |
| unsupported_video_type | 扩展名不是支持的视频类型 |
| host_multimodal_handoff_missing | 宿主只能返回文字/JSON，不能返回原生多模态块 |
| model_video_input_not_supported | 宿主当前模型没有视频输入类型 |
| video_not_forwarded | 视频块生成了，但未进入下一次模型请求 |
| model_response_not_received | 模型未返回可用结果 |
