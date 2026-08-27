---
name: english-oral-video-assessment
description: "Use when an agent must send an original interview video to a video-capable model and evaluate English speaking performance from the model's returned video-and-audio understanding. This skill uses a direct video-model bridge; it does not replace the video with extracted frames, WAV files, or RMS statistics."
---

# 英语口语视频直传评估

## 这项 Skill 真正解决什么问题

当前 Pi 的普通 `Read`/`@file` 通道只能把图片作为原生视觉附件交给当前模型，不能因为安装了 Skill 就凭空增加 MP4 输入类型。因此本 Skill 使用一个明确的视频模型桥接器：

```text
Pi 智能体
  → scripts/send_video_to_model.py
  → 百炼 Qwen3.5-Omni（原始 MP4 作为 video_url）
  → 模型返回的画面+音频理解结果
  → Pi 智能体整理口语评估
```

脚本的成功状态只在视频请求真正被视频模型接口接受、并且接口返回模型结果后成立。文件路径、下载成功、文件大小、脚本启动成功，都不能单独证明模型看过视频。

## 硬性规则

- 必须把原始视频作为 `video_url` 发送给支持视频理解的模型；不能用抽帧、提取 WAV、RMS 音量或转写替代视频输入。
- 不得把“已下载”“已核验”“准备发送”写成“模型已收到”。只认脚本 JSON 中的 `ok=true`、`video_sent=true` 和 `transport.input_type=video_url`。
- 不能绕过登录、验证码、权限、过期链接或访问控制。拿不到原始视频就停止评分并说明原因。
- 视频模型没有返回结果时，不给口语分数，不凭转写或文件元数据猜发音、语速和停顿。
- 视频会被发送到百炼外部服务。处理候选人面试视频前，应确认用户有权这样传输。

## 配置

脚本只从环境变量读取密钥，不在参数、日志或输出中打印密钥：

```powershell
$env:DASHSCOPE_API_KEY = "你的百炼 API Key"
```

默认模型是 `qwen3.5-omni-plus`。也可以设置 `VIDEO_MODEL_NAME`，或在命令中传 `--model`。默认接口地址是百炼兼容接口；如果使用业务空间专属地址，设置 `DASHSCOPE_BASE_URL`。

## 必须执行的流程

### 1. 准备原始视频

- 如果已经有本地 MP4/MOV/MKV/AVI 等视频，直接使用它，不经过本地媒体分析。
- 如果记录里是 `bsurl.cn/v2/` 的 iTalent 短链，先运行本技能的短链解析脚本拿到真实视频：

```text
node "<skill-dir>/scripts/resolve_italent_video.mjs" "<原始链接>" "<输出视频路径>"
```

只有解析脚本明确输出 `ok: true` 且生成了视频文件，才进入下一步。该脚本只负责获取原始 MP4，不负责评价视频。

### 2. 直接调用视频模型

对每条可评价视频分别调用：

```text
python "<skill-dir>/scripts/send_video_to_model.py" "<视频绝对路径>" --prompt-file "<评估提示词文件>"
```

也可以直接传提示词：

```text
python "<skill-dir>/scripts/send_video_to_model.py" "<视频绝对路径>" --prompt "请直接观看并听取视频，给出带时间戳的英语口语分析。"
```

脚本传输策略如下，但两条都发送原始视频：

- 小文件：原始 MP4 编码为 Base64 Data URL，放入 `video_url.url`。
- 大文件：调用百炼临时上传接口上传原始 MP4，再把返回的 `oss://` 视频地址放入 `video_url.url`，并带上服务要求的资源解析请求头。

百炼临时视频 URL 有效期有限，只用于当前评估，不要把它当成长期文件链接。脚本不会调用 ffmpeg，也不会生成帧或 WAV 作为模型输入。

### 3. 检查脚本 JSON

只有类似下面的状态才可以继续：

```json
{
  "ok": true,
  "video_sent": true,
  "transport": {
    "input_type": "video_url",
    "model_response_received": true
  },
  "model_response": {
    "text": "模型对视频和音频的返回结果"
  }
}
```

如果出现 `missing_api_key`、`provider_http_error`、`upload_network_error`、`empty_model_response` 或其他错误，原样记录错误代码和原因，停止该条视频的能力评分。不要把错误状态改写成成功。

完整字段定义见 [references/video-model-contract.md](references/video-model-contract.md)。

### 4. 让视频模型输出可评分证据

传给模型的提示词至少要求它：

1. 直接理解视频中的画面和原始音频，不根据文件名猜测。
2. 区分候选人、考官和其他声音；无法区分时明确说证据不足。
3. 给出可回指的时间戳或时间段。
4. 转录听到的英语时保持原意；不确定的词用“不确定”标记，不补写。
5. 分析持续表达、停顿功能、false start、自我纠正、重复、重音、节奏、连读、弱读、语调和可理解度。
6. 把画面事实和口语能力分开，不能因外貌、性别、背景、设备音量或地域口音扣分。

## 口语评估输出

基于 `model_response.text` 整理以下结构。没有视频模型成功结果的片段写“无法可靠评价”，不要填猜测分数：

```text
【视频模型输入】
- 视频文件/来源：
- 视频模型：
- 是否真正发送原始视频：是/否
- 传输方式：inline_data_url / temporary_oss / remote_url
- 模型是否返回结果：是/否
- 输入失败原因（如有）：

【视频与音频可评价性】
- 候选人声音是否完整：
- 是否能区分候选人与考官：
- 画面或音频是否有遮挡、断音、严重噪声或多人重叠：
- 可回指的时间戳：
- 证据置信度：

【英语口语评价】
1. 流利与连贯
- 建议分数：/9 或未评分
- 具体表现：
- 时间戳证据：
- 训练建议：

2. 词汇资源
- 建议分数：/9 或未评分
- 具体表现：
- 原句/时间戳：
- 训练建议：

3. 语法范围与准确性
- 建议分数：/9 或未评分
- 具体表现：
- 原句/时间戳：
- 修改建议：
- 训练建议：

4. 发音
- 建议分数：/9 或未评分
- 可理解度：
- 单音、词尾和重音：
- 句子重音、节奏、连读、弱读和语调：
- 时间戳证据：
- 训练建议：

【最优先改进的三个问题】
1. 问题；视频/音频证据；理解影响；练习方法；重复材料
2. 问题；视频/音频证据；理解影响；练习方法；重复材料
3. 问题；视频/音频证据；理解影响；练习方法；重复材料

【最终结论】
- 流利与连贯：
- 词汇资源：
- 语法范围与准确性：
- 发音：
- 四项平均分：仅在四项均可靠可评分时计算
- 整体置信度：
- 说明：这不是官方 IELTS 成绩。
```

## 失败处理

- 本地文件不存在、为空或扩展名不支持：记录 `video_not_found`、`empty_video` 或 `unsupported_video_type`，不评分。
- 没有 `DASHSCOPE_API_KEY`：记录 `missing_api_key`，不能假装已发送。
- 视频过大：不要自己抽帧；脚本会自动使用百炼临时 OSS 上传。上传失败就停止该条视频。
- 视频模型接口返回 4xx/5xx 或空结果：记录服务端状态，相关片段标记“无法可靠评价”。
- 只有文字转写而没有视频模型成功结果：只能转交文字版评估，不能给真实发音、真实停顿或画面相关结论。
