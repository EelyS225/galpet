---
name: expression-director
description: 把回复情绪映射到桌宠表情帧和简单动作。
when_to_use: ["after_reply"]
tools: ["set_expression"]
model: none
---

# 表情导演

这是**效果技能**，不调用 LLM。

## 情绪 → 素材

| emotion | 目录 | 动作 |
|---|---|---|
| neutral | `assets/pet/neutral/` | 呼吸 |
| smug | `assets/pet/smug/` | 微微前倾 |
| pout | `assets/pet/pout/` | 扭头 |
| surprised | `assets/pet/surprised/` | 后仰/小跳 |
| sad | `assets/pet/sad/` | 低头 |
| angry | `assets/pet/angry/` | 抱臂 |
| thinking | `assets/pet/thinking/` | 歪头 |

- 每个目录放 `frame_*.png`；没有素材时用占位图。
- 表情持续到下一句回复或 8 秒；随后回到 `neutral`。
- 不要在一条回复里连续切 3 个以上表情。
- `motion` 只做轻微位移/缩放，不遮挡游戏对话框。
- 语音播放时保持当前表情，语音结束后再回 neutral。
