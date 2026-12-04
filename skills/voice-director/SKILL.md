---
name: voice-director
description: 把回复文本和情绪映射到 GPT-SoVITS 参考音频、合成参数与播放队列。
when_to_use: ["after_reply"]
tools: ["tts"]
model: none
---

# 语音导演

这是**效果技能**，不调用 LLM。它消费主回复里的 `say`、`emotion` 和 `voice` 字段。
实际实现位于 `galpet/voice/`；本文件只说明映射和调参入口。

## 文本清理

- 去掉括号动作、舞台说明、Markdown、URL。
- 省略号保留为停顿，不读成“点点点”。
- 超过 `voice.max_chars` 时截到最后一句完整标点。
- 不朗读行号、证据 ID、JSON、变量名。

## 情绪映射

参考音频在 `assets/voice_refs/`，文本/语言在 `refs.json`。
`neutral` 配了两段参考，按句子 hash 稳定选一段，避免每句一个音色。

| emotion | 参考音频 | 语气 | 额外参数 |
|---|---|---|---|
| neutral | normal1 / normal2 | 平常 | 默认 |
| smug | ironic | 得意、嘲讽 | speed 0.98 |
| pout | angry | 嘴硬、短促 | speed 1.06 |
| surprised | high | 提高音调 | speed 1.05 |
| sad | soft | 放慢 | speed 0.92 |
| angry | angry | 压低、加快 | speed 1.08 |
| thinking | asking | 迟疑、反问 | speed 0.95 |

参考音频缺失时回退到 `neutral`；仍失败则只显示文字，不影响主流程。

## GPT-SoVITS 请求

POST `http://127.0.0.1:9880/tts`。服务由 `voice.auto_start` 决定是否自动拉起；
模型为 v2Pro 底模 + 大藏里想奈 v2Pro 微调权重。

固定参数（`config.toml` 的 `[voice]`）：

```toml
text_split_method = "cut0"   # 短句不切分，最快
top_k = 15
top_p = 1.0
temperature = 1.0
speed_factor = 1.0
repetition_penalty = 1.35
fragment_interval = 0.3
```

## 队列与缓存

- 生成线程每产出一句就调用 `TTSEngine.prepare()`，合成 worker 在后台生成；
  播放线程还在念上一句时，下一句音频已经在路上。
- 缓存键：`sha1(请求参数 + 参考音频路径/大小/mtime)`，文件在 `data/voice_cache/`。
- 单句合成超过 `voice.wait_timeout_seconds` 就先显示文字，不阻塞回复。
- 新问题/打断：丢弃未合成任务，`sounddevice.stop()` 立即停止当前音频。
- 调音色时用 `python -m galpet.main --voice-test "文本" --voice-emotion smug`。
