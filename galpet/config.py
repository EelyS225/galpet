"""读取 config.toml，解析游戏、模型、触发、语音与隐私设置。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]


PROJECT_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class GameProfile:
    id: str
    title: str
    process: str
    ocr_profile: str


@dataclass(frozen=True)
class LLMSettings:
    provider: str = "deepseek"
    base_url: str = ""
    text_model: str = ""
    gemini_model: str = "gemini-2.5-flash"
    api_key_env: str = "GALPET_API_KEY"
    temperature: float = 0.8
    max_tokens: int = 8192
    timeout_seconds: float = 45.0
    disable_thinking: bool = False
    api_key: str = field(default="", repr=False)


@dataclass(frozen=True)
class MemorySettings:
    min_lines: int = 80
    max_recent_lines: int = 80
    max_context_chars: int = 36000
    # 思考模型的 reasoning token 也计入输出预算；留足空间避免 JSON 被截断。
    summary_max_tokens: int = 8192
    summary_retry_max_tokens: int = 8192
    input_max_tokens: int = 24000
    context_max_tokens: int = 20000
    tool_max_tokens: int = 1200
    batch_events: int = 80
    retry_seconds: float = 60.0
    # 后台整理长批次使用独立读取超时，不延长聊天首句等待。
    request_timeout_seconds: float = 180.0
    chapter_scene_count: int = 5
    # 回复结束后强制整理的最低事件数；低于它留到下一批，控制 token。
    after_reply_min_events: int = 80
    fact_limit: int = 6
    character_limit: int = 4
    association_limit: int = 6
    retrieval_limit: int = 6
    companion_min_turns: int = 6
    companion_context_tokens: int = 220
    # 存储上限与检索条数独立；超限时从最早的内容开始压缩约一半。
    raw_event_limit: int = 2000
    raw_text_char_limit: int = 2000000
    stored_fact_limit: int = 1000
    stored_association_limit: int = 1000
    stored_character_limit: int = 200
    stored_scene_limit: int = 240
    stored_chapter_limit: int = 24
    character_version_limit: int = 8
    plot_miss_limit: int = 300
    character_miss_limit: int = 300
    fact_miss_limit: int = 100
    association_miss_limit: int = 100
    prediction_miss_limit: int = 100
    reaction_miss_limit: int = 100
    important_character_hits: int = 50
    # 记忆目录只给模型“库目录”，详细内容由工具按需查。
    catalog_max_tokens: int = 900
    # 复合遗忘时钟：回复轮数 + 已读事件/场景折算。阅读但不聊天也会推进衰减。
    decay_events_per_clock: int = 40
    decay_scenes_per_clock: int = 4


@dataclass(frozen=True)
class AgentSettings:
    fast_recent_lines: int = 6
    # 带思考的模型会先花 token 推理，预算太小会导致 content 为空或 JSON 截断。
    fast_max_tokens: int = 2048
    fast_context_tokens: int = 900
    reply_max_tokens: int = 2048
    followup_max_tokens: int = 2048
    utterance_max_chars: int = 60
    # 第一句刻意更短：只求先接住，降低首次 TTS 合成等待。
    first_utterance_max_chars: int = 30
    # 玩家提问时允许的推进总句数上限；模型可提前 done，也可按问题决定用几句。
    flow_max_utterances: int = 6
    max_messages: int = 3
    max_steps: int = 4
    # 首句不开放工具；后续最多两轮按需检索，可先定位再查详情，每轮可查多项。
    tool_rounds: int = 2
    analysis_enabled: bool = True
    # live 启动时用一次合成请求预热模型/中转，避免第一次回复吃冷启动。
    warmup_on_start: bool = True


DEFAULT_INTENSITY_KEYWORDS = (
    "不是吧", "怎么会", "怎么可能", "骗人", "住手", "别过来", "快跑",
    "对不起", "再见", "死了", "告白", "真相", "背叛", "！？", "？！",
)


@dataclass(frozen=True)
class TriggerSettings:
    idle_seconds: float = 45.0
    reading_seconds_per_char: float = 0.12
    # 台词越长，允许的阅读时间越多；这是额外阅读时间的上限。
    reading_extra_max_seconds: float = 60.0
    intensity_threshold: float = 0.7
    # 强情绪台词的关键词；命中越多，文本强度分越高。
    intensity_keywords: tuple[str, ...] = DEFAULT_INTENSITY_KEYWORDS
    # 强度信号排队后，超过这个时间还没等到页面稳定就丢弃，避免很久以后突然冒一句。
    pending_ttl_seconds: float = 20.0
    cooldown_seconds: float = 90.0
    max_unsolicited_per_10min: int = 3
    # 玩家刚点过桌宠/切回游戏时，允许在短暂宽限内仍按“游戏在前台”触发。
    foreground_grace_seconds: float = 8.0
    # 0 关闭主动搭话；1 低 / 2 中 / 3 高 / 4 超高。右键菜单可运行时调整。
    chattiness: int = 2


@dataclass(frozen=True)
class VoiceSettings:
    enabled: bool = True
    endpoint: str = "http://127.0.0.1:9880"
    refs_dir: str = ""
    refs_file: str = "refs.json"
    text_lang: str = "zh"
    prompt_lang: str = "ja"
    max_chars: int = 120
    # GPT-SoVITS api_v2.py sidecar: 已启动则复用，否则按需拉起。
    auto_start: bool = False
    keep_server_alive: bool = False
    server_dir: str = ""
    server_python: str = "runtime/python.exe"
    server_script: str = "api_v2.py"
    reference_cache_size: int = 0
    server_config: str = ""
    # 空值保留已有服务的档位，自管服务默认 above_normal。
    gpu_priority: str = ""
    # 实际合成期间临时提高已确认的本机服务档位。空值沿用服务原档。
    gpu_synthesis_priority: str = ""
    startup_timeout_seconds: float = 120.0
    request_timeout_seconds: float = 30.0
    # 单句等待合成的最长时间；0 表示一直等到合成完成或明确失败。
    # 抢 GPU 时单句可能超过 10 秒；设成有限值会丢句，默认不丢。
    wait_timeout_seconds: float = 0.0
    # GPT-SoVITS 推理模式：0 整段返回；1/2/3 逐块返回（2 为默认流式推理）。
    # 客户端按块播放时只改变等待方式，不改参考音频和采样参数。
    streaming_mode: int = 2
    # 播放前先攒多少毫秒音频再开口；太小会在块交界处断音，太大增加首句延迟。
    prebuffer_ms: int = 350
    warmup: bool = True
    warmup_delay_seconds: float = 0.0
    output_device: str = ""
    volume: float = 1.0
    cache_dir: str = ""
    cache_max_mb: int = 128
    # 超过这个时间没再被命中的合成缓存直接删除；0 表示只按容量淘汰。
    cache_keep_seconds: float = 7 * 86400
    # 固定合成参数；调好音色后不需要每句改。
    text_split_method: str = "cut0"
    top_k: int = 15
    top_p: float = 1.0
    temperature: float = 1.0
    speed_factor: float = 1.0
    repetition_penalty: float = 1.35
    fragment_interval: float = 0.3
    seed: int = -1


@dataclass(frozen=True)
class PersonaSettings:
    # 角色卡 + 仿真提示词目录；相对路径按 project_dir 解析。
    dir: str = "persona/fairy"
    name: str = "Fairy"


@dataclass(frozen=True)
class UiSettings:
    pet_scale: float = 0.65
    always_on_top: bool = True
    # fairy_eye = 动态机械眼；images = assets/pet/<emotion>/frame_*.png。
    mascot: str = "fairy_eye"


@dataclass(frozen=True)
class AppConfig:
    path: Path
    project_dir: Path
    data_dir: Path
    legacy_db_path: Path
    game: GameProfile | None
    log_path: Path
    trace_path: Path
    games: dict[str, GameProfile]
    llm: LLMSettings
    memory: MemorySettings
    agent: AgentSettings
    trigger: TriggerSettings
    voice: VoiceSettings
    ui: UiSettings
    persona: PersonaSettings
    character: str
    voice_configs: dict[str, str]
    voice_endpoints: dict[str, str]

    def for_session(self, game_id: str, character: str) -> AppConfig:
        if character not in {"fairy", "resona"}:
            raise ValueError(f"未知角色：{character}")
        fairy = character == "fairy"
        return replace(
            self, game=self.games[game_id], character=character,
            persona=PersonaSettings(
                str(self.project_dir / ("persona/fairy" if fairy else "persona")),
                "Fairy" if fairy else "里想奈",
            ),
            ui=replace(self.ui, mascot="fairy_eye" if fairy else "images"),
            voice=replace(
                self.voice, refs_dir="assets/voice_refs/fairy" if fairy else "assets/voice_refs",
                prompt_lang="zh" if fairy else "ja",
                server_config=self.voice_configs[character],
                endpoint=self.voice_endpoints[character],
            ),
        )

    @property
    def db_path(self) -> Path:
        if self.game is None:
            raise ValueError("请先选择游戏")
        return self.data_dir / "games" / self.game.id / "memory.sqlite3"


def _as_path(value: str | Path, base: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else base / path


def _game_profile(game_id: str, data: dict[str, Any]) -> GameProfile:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", game_id) or re.fullmatch(
        r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", game_id,
    ):
        raise ValueError(f"游戏 ID 无效：{game_id}（仅用小写英文字母、数字、下划线或连字符）")
    process = str(data.get("process", "")).strip()
    if not process.lower().endswith(".exe") or process != Path(process).name:
        raise ValueError(f"{game_id} 的 process 请填写游戏 EXE 文件名")
    profile = str(data.get("ocr_profile", "zzz" if game_id == "zzz" else "generic"))
    if profile not in {"zzz", "generic"}:
        raise ValueError(f"{game_id} 的 ocr_profile 须为 generic 或 zzz")
    return GameProfile(game_id, str(data.get("title", game_id)), process, profile)


def load_config(path: str | Path | None = None) -> AppConfig:
    config_path = Path(path) if path else PROJECT_DIR / "config.toml"
    config_path = config_path.expanduser().resolve()
    with config_path.open("rb") as fh:
        raw = tomllib.load(fh)

    app = raw.get("app", {})
    project_dir = _as_path(app.get("project_dir", PROJECT_DIR), config_path.parent)
    data_dir = _as_path(app.get("data_dir", "data"), project_dir)
    legacy_db_path = _as_path(app.get("db_path", data_dir / "galpet.sqlite3"), project_dir)
    log_path = _as_path(app.get("log_path", data_dir / "galpet.log"), project_dir)
    trace_path = _as_path(app.get("trace_path", data_dir / "trace.jsonl"), project_dir)

    games = {
        game_id: _game_profile(game_id, data)
        for game_id, data in raw.get("games", {}).items()
        if data.get("enabled", True) and data.get("adapter", "ocr") == "ocr"
    }

    llm_raw = raw.get("llm", {})
    llm = LLMSettings(
        provider=str(llm_raw.get("provider", "deepseek")),
        base_url=str(llm_raw.get("base_url", "")),
        text_model=str(llm_raw.get("text_model", "")),
        gemini_model=str(llm_raw.get("gemini_model", "gemini-2.5-flash")),
        api_key_env=str(llm_raw.get("api_key_env", "GALPET_API_KEY")),
        api_key=str(llm_raw.get("api_key", "")).strip(),
        disable_thinking=llm_raw.get("disable_thinking") is True,
        temperature=float(llm_raw.get("temperature", 0.8)),
        max_tokens=int(llm_raw.get("max_tokens", 8192)),
        timeout_seconds=float(llm_raw.get("timeout_seconds", 45.0)),
    )

    memory_raw = raw.get("memory", {})
    memory = MemorySettings(
        **{name: max(1, int(memory_raw.get(name, field.default)))
           for name, field in MemorySettings.__dataclass_fields__.items()
           if name in {"raw_event_limit", "raw_text_char_limit", "stored_fact_limit",
                       "stored_association_limit", "stored_character_limit", "stored_scene_limit",
                       "stored_chapter_limit", "character_version_limit", "plot_miss_limit",
                       "character_miss_limit", "fact_miss_limit", "association_miss_limit",
                       "prediction_miss_limit", "reaction_miss_limit", "important_character_hits",
                       "catalog_max_tokens", "decay_events_per_clock", "decay_scenes_per_clock"}},
        companion_min_turns=max(1, int(memory_raw.get("companion_min_turns", 6))),
        companion_context_tokens=max(0, int(memory_raw.get("companion_context_tokens", 220))),
        min_lines=int(memory_raw.get("min_lines", 80)),
        max_recent_lines=int(memory_raw.get("max_recent_lines", 80)),
        max_context_chars=int(memory_raw.get("max_context_chars", 36000)),
        summary_max_tokens=int(memory_raw.get("summary_max_tokens", 8192)),
        summary_retry_max_tokens=max(64, int(memory_raw.get("summary_retry_max_tokens", 8192))),
        input_max_tokens=int(memory_raw.get("input_max_tokens", 24000)),
        context_max_tokens=int(memory_raw.get("context_max_tokens", 20000)),
        tool_max_tokens=int(memory_raw.get("tool_max_tokens", 1200)),
        batch_events=int(memory_raw.get("batch_events", 80)),
        retry_seconds=float(memory_raw.get("retry_seconds", 60.0)),
        request_timeout_seconds=max(1.0, float(memory_raw.get("request_timeout_seconds", 180.0))),
        chapter_scene_count=int(memory_raw.get("chapter_scene_count", 5)),
        after_reply_min_events=int(memory_raw.get("after_reply_min_events", 80)),
        fact_limit=int(memory_raw.get("fact_limit", 6)),
        character_limit=int(memory_raw.get("character_limit", 4)),
        association_limit=int(memory_raw.get("association_limit", 6)),
        retrieval_limit=int(memory_raw.get("retrieval_limit", 6)),
    )

    agent_raw = raw.get("agent", {})
    agent = AgentSettings(
        fast_recent_lines=int(agent_raw.get("fast_recent_lines", 6)),
        fast_max_tokens=int(agent_raw.get("fast_max_tokens", 2048)),
        fast_context_tokens=int(agent_raw.get("fast_context_tokens", 900)),
        reply_max_tokens=int(agent_raw.get("reply_max_tokens", 2048)),
        followup_max_tokens=int(agent_raw.get("followup_max_tokens", 2048)),
        utterance_max_chars=int(agent_raw.get("utterance_max_chars", 60)),
        first_utterance_max_chars=int(agent_raw.get("first_utterance_max_chars", 30)),
        flow_max_utterances=int(agent_raw.get("flow_max_utterances", 6)),
        max_messages=int(agent_raw.get("max_messages", 3)),
        max_steps=int(agent_raw.get("max_steps", 4)),
        tool_rounds=max(0, int(agent_raw.get("tool_rounds", 2))),
        analysis_enabled=bool(agent_raw.get("analysis_enabled", True)),
        warmup_on_start=bool(agent_raw.get("warmup_on_start", True)),
    )

    trigger_raw = raw.get("trigger", {})
    keywords_raw = trigger_raw.get("intensity_keywords")
    keywords = (
        tuple(str(item).strip() for item in keywords_raw if str(item).strip())
        if isinstance(keywords_raw, list)
        else DEFAULT_INTENSITY_KEYWORDS
    )
    trigger = TriggerSettings(
        idle_seconds=float(trigger_raw.get("idle_seconds", 45.0)),
        reading_seconds_per_char=float(trigger_raw.get("reading_seconds_per_char", 0.12)),
        reading_extra_max_seconds=max(
            0.0, float(trigger_raw.get("reading_extra_max_seconds", 60.0)),
        ),
        intensity_threshold=float(trigger_raw.get("intensity_threshold", 0.7)),
        intensity_keywords=keywords,
        pending_ttl_seconds=max(
            0.0, float(trigger_raw.get("pending_ttl_seconds", 20.0)),
        ),
        cooldown_seconds=float(trigger_raw.get("cooldown_seconds", 90.0)),
        max_unsolicited_per_10min=int(trigger_raw.get("max_unsolicited_per_10min", 3)),
        foreground_grace_seconds=max(
            0.0, float(trigger_raw.get("foreground_grace_seconds", 8.0)),
        ),
        chattiness=int(trigger_raw.get("chattiness", 2)),
    )

    voice_raw = raw.get("voice", {})
    voice = VoiceSettings(
        enabled=bool(voice_raw.get("enabled", True)),
        endpoint=str(voice_raw.get("endpoint", "http://127.0.0.1:9880")),
        text_lang=str(voice_raw.get("text_lang", "zh")),
        max_chars=max(1, int(voice_raw.get("max_chars", 120))),
        auto_start=bool(voice_raw.get("auto_start", False)),
        keep_server_alive=voice_raw.get("keep_server_alive") is True,
        server_dir=str(voice_raw.get("server_dir", "")),
        server_python=str(voice_raw.get("server_python", "runtime/python.exe")),
        server_script=str(voice_raw.get("server_script", "api_v2.py")),
        reference_cache_size=min(16, max(0, int(voice_raw.get("reference_cache_size", 0)))),
        gpu_priority=str(voice_raw.get("gpu_priority", "")).strip().lower(),
        gpu_synthesis_priority=str(voice_raw.get("gpu_synthesis_priority", "")).strip().lower(),
        startup_timeout_seconds=max(
            1.0, float(voice_raw.get("startup_timeout_seconds", 120.0)),
        ),
        request_timeout_seconds=max(
            1.0, float(voice_raw.get("request_timeout_seconds", 30.0)),
        ),
        wait_timeout_seconds=max(
            0.0, float(voice_raw.get("wait_timeout_seconds", 0.0)),
        ),
        streaming_mode=min(3, max(0, int(voice_raw.get("streaming_mode", 2)))),
        prebuffer_ms=min(2000, max(0, int(voice_raw.get("prebuffer_ms", 350)))),
        warmup=bool(voice_raw.get("warmup", True)),
        warmup_delay_seconds=max(
            0.0, float(voice_raw.get("warmup_delay_seconds", 0.0)),
        ),
        output_device=str(voice_raw.get("output_device", "")),
        volume=min(2.0, max(0.0, float(voice_raw.get("volume", 1.0)))),
        cache_dir=str(voice_raw.get("cache_dir", "")),
        cache_max_mb=max(0, int(voice_raw.get("cache_max_mb", 128))),
        cache_keep_seconds=max(
            0.0, float(voice_raw.get("cache_keep_seconds", 7 * 86400)),
        ),
        text_split_method=str(voice_raw.get("text_split_method", "cut0")),
        top_k=min(100, max(1, int(voice_raw.get("top_k", 15)))),
        top_p=min(1.0, max(0.01, float(voice_raw.get("top_p", 1.0)))),
        temperature=min(2.0, max(0.05, float(voice_raw.get("temperature", 1.0)))),
        speed_factor=min(2.0, max(0.5, float(voice_raw.get("speed_factor", 1.0)))),
        repetition_penalty=min(
            3.0, max(0.5, float(voice_raw.get("repetition_penalty", 1.35))),
        ),
        fragment_interval=min(
            2.0, max(0.0, float(voice_raw.get("fragment_interval", 0.3))),
        ),
        seed=int(voice_raw.get("seed", -1)),
    )

    ui_raw = raw.get("ui", {})
    ui = UiSettings(
        pet_scale=float(ui_raw.get("pet_scale", 0.65)),
        always_on_top=bool(ui_raw.get("always_on_top", True)),
    )

    character = str(raw.get("persona", {}).get("default", "fairy"))
    if character not in {"fairy", "resona"}:
        raise ValueError("persona.default 须为 fairy 或 resona")
    voice_configs = {
        key: str(_as_path(raw.get("characters", {}).get(key, {}).get("server_config", default), project_dir))
        for key, default in {
            "fairy": str(project_dir / "assets/voice/tts_infer.fairy.yaml"),
            "resona": str(project_dir / "assets/voice/tts_infer.galpet.yaml"),
        }.items()
    }
    for directory in (data_dir, log_path.parent, trace_path.parent):
        directory.mkdir(parents=True, exist_ok=True)

    return AppConfig(
        path=config_path,
        project_dir=project_dir,
        data_dir=data_dir,
        game=None,
        legacy_db_path=legacy_db_path,
        log_path=log_path,
        trace_path=trace_path,
        games=games,
        llm=llm,
        memory=memory,
        agent=agent,
        trigger=trigger,
        voice=voice,
        ui=ui,
        persona=PersonaSettings(),
        character=character,
        voice_configs=voice_configs,
        voice_endpoints={
            key: str(raw.get("characters", {}).get(key, {}).get("endpoint", voice.endpoint))
            for key in voice_configs
        },
    )
