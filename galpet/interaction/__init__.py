"""多轮回复与语音队列。

生成线程产出一句就入队，播放线程立刻开口；上一句还在播放时，下一句已经在生成。
语音实现只需遵循 SpeechSink，不影响回复调度。
"""

from galpet.interaction.director import InteractionDirector, parse_utterance
from galpet.interaction.modes import ReplyTool, classify_reply_tool
from galpet.interaction.speech import (
    ConsoleSink,
    SpeechSink,
    SpeechStream,
    Utterance,
)

__all__ = [
    "ConsoleSink",
    "InteractionDirector",
    "ReplyTool",
    "SpeechSink",
    "SpeechStream",
    "Utterance",
    "classify_reply_tool",
    "parse_utterance",
]
