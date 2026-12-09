"""选择游戏并启动桌宠、OCR 和陪玩服务。"""

from __future__ import annotations

import logging
import queue
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from galpet.config import AppConfig
from galpet.core.trace import TRACE
from galpet.interaction import InteractionDirector
from galpet.live import LiveService
from galpet.llm.client import LLMClient
from galpet.memory.context import ContextComposer
from galpet.memory.store import Store
from galpet.memory.worker import MemoryWorker
from galpet.ocr_process import OCRProcessManager
from galpet.recording import PreparedPlayback, consume_intro_request, load_intro
from galpet.runtime import persist_stream, prepare_store, warm_up_llm
from galpet.ui.polished_pet import CHATTINESS_LABELS, PetSpeechSink, PetWindow
from galpet.voice import VoiceService, build_voice

log = logging.getLogger(__name__)


class UiController:
    def __init__(
        self, config: AppConfig, store: Store,
        director: InteractionDirector | None,
        worker: MemoryWorker | None,
        ui_queue: queue.Queue,
        voice: VoiceService | None = None,
        ocr: OCRProcessManager | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.director = director
        self.worker = worker
        self.ui_queue = ui_queue
        self.voice = voice
        self.ocr = ocr
        self.pet: PetWindow | None = None
        self.service: LiveService | None = None
        self.active: dict | None = None
        self.retired: list[dict] = []
        self._closed = False
        self._ocr_selector = None
        self.recording: PreparedPlayback | None = None
        self.recording_mode = False

    def attach(self, pet: PetWindow, service: LiveService | None) -> None:
        self.pet = pet
        self.service = service

    def make_sink(self, game_id: str):
        base = PetSpeechSink(self.ui_queue, game_id)
        return self.voice.wrap(base) if self.voice is not None else base

    # ------------------------------------------------------------------ actions
    def _cancel_active(self) -> None:
        if self.active is None:
            return
        active, self.active = self.active, None
        active["stream"].cancel()
        persist_stream(self.store, active["game_id"], active["branch_id"],
                       "user", active["stream"])
        # 播放线程可能正在从 interrupt 返回，下一次 tick 再收尾，避免丢失正在显示的句子。
        self.retired.append(active)

    def ask(self, text: str) -> None:
        text = text.strip()
        if not text or self.pet is None:
            return
        if self.director is None:
            self.pet.show_error("未配置 API Key")
            return
        self.end_recording()
        game_id = self.config.game.id
        self._cancel_active()
        if self.service is not None:
            self.service.set_paused(True)
            self.service.cancel_streams()
        branch_id = self.store.ensure_branch(game_id, "main")
        stream = self.director.start(
            game_id, branch_id, trigger_kind="user",
            trigger_reason="玩家主动提问", user_text=text,
            sink=self.make_sink(game_id),
        )
        self.active = {"stream": stream, "game_id": game_id, "branch_id": branch_id}
        self.pet.set_thinking()

    def stop_speaking(self) -> None:
        self.end_recording()
        self._cancel_active()
        if self.service is not None:
            self.service.cancel_streams()
            self.service.set_paused(False)
        self.ui_queue.put(("idle", "", None))

    def play_intro(self) -> None:
        if self.pet is None:
            return
        if self.voice is None:
            self.pet.show_error("语音播放尚未就绪")
            return
        try:
            prepared = load_intro(self.config.data_dir, self.config.character)
        except (OSError, ValueError, KeyError) as exc:
            self.pet.show_error(f"预录介绍尚未就绪：{exc}")
            return
        self.end_recording()
        self._cancel_active()
        if self.service is not None:
            self.service.set_paused(True)
            self.service.cancel_streams()
        self.voice.engine.cancel()
        self.recording_mode = True
        self.recording = PreparedPlayback(prepared, PetSpeechSink(self.ui_queue, self.config.game.id),
                                           self.voice.player).start()
        self.pet.show_notice("3 秒后播放介绍，请切回游戏取景。")

    def end_recording(self) -> None:
        if self.recording is not None:
            self.recording.cancel()
            self.recording = None
        if self.recording_mode and self.service is not None:
            self.service.set_paused(False)
        self.recording_mode = False

    def on_live_finished(self, game_id: str) -> None:
        # live 线程不能直接碰 Tk，投递到 UI 队列。
        if self.active is None:
            self.ui_queue.put(("idle", game_id, None))

    def toggle_ocr(self) -> None:
        if self.ocr is None:
            if self.pet is not None:
                self.pet.show_error("没有启用的 OCR 游戏")
            return
        enabled = self.ocr.toggle()
        if self.pet is not None:
            self.pet.show_notice("OCR 已开启" if enabled else "OCR 已暂停")

    def restart_ocr(self) -> None:
        if self.ocr is None:
            if self.pet is not None:
                self.pet.show_error("没有启用的 OCR 游戏")
            return
        self.ocr.restart()
        if self.pet is not None:
            self.pet.show_notice("OCR 采集器正在重启")

    def ocr_status(self) -> str:
        return self.ocr.status_text() if self.ocr is not None else "OCR：未配置"

    def select_ocr_region(self) -> None:
        game = self.config.game
        if game is None or self.pet is None or self._ocr_selector is not None:
            return
        from galpet.ui.ocr_region import OCRRegionSelector

        def finished(region):
            self._ocr_selector = None
            if region is None:
                self.pet.show_notice("已取消框选，保留原识别区域")
                return
            try:
                self.ocr.control.set_region(game.id, region)
            except OSError as exc:
                self.pet.show_error(f"识别区域保存失败：{exc}")
                return
            self.pet.show_notice("识别区域已保存，切回游戏后生效")

        try:
            self._ocr_selector = OCRRegionSelector(self.pet.root, game.process, finished)
        except (OSError, ValueError, tk.TclError) as exc:
            self.pet.show_error(str(exc))

    def reset_ocr_region(self) -> None:
        game = self.config.game
        if game is None:
            return
        try:
            self.ocr.control.set_region(game.id, None)
        except OSError as exc:
            self.pet.show_error(f"识别区域保存失败：{exc}")
            return
        self.pet.show_notice("已恢复默认识别区域")

    def set_chattiness(self, level: int) -> None:
        """右键菜单切换主动搭话频率；立即对当前游戏生效。"""
        level = max(1, min(4, int(level)))
        if self.service is not None:
            self.service.set_chattiness(level)
        if self.pet is not None:
            self.pet.show_notice(f"话痨程度：{CHATTINESS_LABELS.get(level, level)}")

    def set_voice_volume(self, volume: float) -> None:
        if self.voice is not None:
            self.voice.player.set_volume(volume)

    # -------------------------------------------------------------------- tick
    def tick(self) -> None:
        if self.config.character == 'fairy' and consume_intro_request(self.config.data_dir):
            self.play_intro()
        if self.recording is not None and self.recording.done.is_set():
            if self.recording.error is not None and self.pet is not None:
                self.pet.show_error(str(self.recording.error))
            self.recording = None
            # 介绍播完仍保持录制模式，避免主动搭话打断风景镜头。
        if self.ocr is not None:
            self.ocr.ensure_running()
        for active in self.retired[:]:
            persist_stream(self.store, active["game_id"], active["branch_id"], "user", active["stream"])
            if active["stream"].playback_done:
                self.retired.remove(active)
        if self.active is not None:
            stream = self.active["stream"]
            if stream.done:
                game_id = self.active["game_id"]
                branch_id = self.active["branch_id"]
                persist_stream(self.store, game_id, branch_id, "user", stream)
                if self.worker is not None:
                    self.worker.request(game_id, branch_id, force=True)
                if self.service is not None and not self.recording_mode:
                    self.service.set_paused(False)
                if self.pet is not None:
                    if stream.error is not None:
                        self.pet.show_error(str(stream.error))
                    else:
                        self.pet.set_idle()
                self.active = None
        if self.pet is not None:
            self.pet.root.after(120, self.tick)

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.end_recording()
        self._cancel_active()
        for active in self.retired:
            active["stream"].wait_playback(0.5)
            persist_stream(self.store, active["game_id"], active["branch_id"], "user", active["stream"])
        self.retired.clear()
        if self.ocr is not None:
            self.ocr.close()
        if self.service is not None:
            self.service.stop()
        if self.worker is not None:
            self.worker.stop()
        self.store.close()


def choose_game(config: AppConfig, current: str | None = None, parent=None) -> str | None:
    window = tk.Toplevel(parent) if parent is not None else tk.Tk()
    window.title("Galpet")
    window.resizable(False, False)
    if parent is not None:
        window.transient(parent)
    if not config.games:
        window.withdraw()
        messagebox.showerror("Galpet", "请先在 config.toml 中添加游戏。", parent=window)
        window.destroy()
        return None

    games = list(config.games.values())
    panel = ttk.Frame(window, padding=18)
    panel.pack()
    ttk.Label(panel, text="选择要陪玩的游戏").pack(anchor="w")
    choice = ttk.Combobox(panel, state="readonly", width=42,
                          values=[f"{game.title} ({game.id})" for game in games])
    choice.pack(pady=10)
    choice.current(next((i for i, game in enumerate(games) if game.id == current), 0))
    selected = None

    def confirm(_event=None):
        nonlocal selected
        selected = games[choice.current()].id
        window.destroy()

    ttk.Button(panel, text="确定", command=confirm).pack(anchor="e")
    window.bind("<Return>", confirm)
    window.bind("<Escape>", lambda _event: window.destroy())
    window.grab_set()
    choice.focus_set()
    window.wait_window()
    return selected


def run_ui(config: AppConfig, game_id: str | None = None) -> int:
    if sys.platform == "win32":
        from galpet.ocr_capture import enable_dpi_awareness
        enable_dpi_awareness()
    if game_id is None:
        game_id = choose_game(config)
    character = config.character
    llm = LLMClient.from_config(config.llm)
    if llm is None:
        log.info("配置模型地址、名称和 API Key 后可使用陪聊")
    elif config.agent.warmup_on_start and game_id is not None:
        threading.Thread(target=warm_up_llm, args=(llm,), name="llm-warmup", daemon=True).start()
    voice = None
    voice_character = None
    debug_port = None
    try:
        while game_id is not None:
            session = config.for_session(game_id, character)
            tail = TRACE.tail(1)
            trace_after = tail[0]["id"] if tail else 0
            if character != voice_character:
                if voice is not None:
                    voice.close()
                voice = build_voice(session) if llm else None
                voice_character = character
            game_id, character, debug_port = run_session(
                session, llm, voice, trace_after=trace_after, debug_port=debug_port,
            )
    finally:
        if voice is not None:
            voice.close(keep_server=config.voice.keep_server_alive)
    return 0


def run_session(config: AppConfig, llm: LLMClient | None,
                voice: VoiceService | None = None, *, trace_after: int = 0,
                debug_port: int | None = None) -> tuple[str | None, str, int | None]:
    store = prepare_store(config)
    game = config.game
    branch = store.ensure_branch(game.id, "main")
    after_event_id = store.cursor(game.id, branch)[0]
    composer = ContextComposer(config) if llm else None
    director = InteractionDirector(config, store, llm, composer) if llm else None
    worker = MemoryWorker(config, llm) if llm else None
    ocr = OCRProcessManager(config)
    ui_queue: queue.Queue = queue.Queue()
    controller = UiController(config, store, director, worker, ui_queue, voice=voice, ocr=ocr)
    service = LiveService(
        config, director, worker, controller.make_sink, after_event_id=after_event_id,
        on_stream_finished=controller.on_live_finished,
    ) if director is not None else None
    next_game = None
    next_character = config.character
    debug = None

    def switch_game():
        nonlocal next_game
        selected = choose_game(config, game.id, pet.root)
        if selected and selected != game.id:
            next_game = selected
            pet.close()

    def switch_character():
        nonlocal next_game, next_character
        next_game = game.id
        next_character = "resona" if config.character == "fairy" else "fairy"
        pet.close()

    def ensure_debug():
        nonlocal debug
        if debug is None:
            from galpet.ui.debug_server import start_debug_server

            try:
                debug = start_debug_server(config, TRACE, trace_after=trace_after, port=debug_port)
            except OSError:
                log.exception("调试台启动失败")
        return debug

    def open_debug():
        import webbrowser

        server = ensure_debug()
        if server is None:
            pet.show_error("调试台启动失败，请查看本地日志")
        elif not webbrowser.open(server.url):
            pet.show_notice(f"在浏览器打开 {server.url}")

    try:
        pet = PetWindow(
            asset_root=config.project_dir / "assets" / "pet",
            state_path=config.data_dir / "ui_state.json",
            ui_queue=ui_queue,
            on_ask=controller.ask,
            game_title=game.title,
            on_switch_game=switch_game,
            on_switch_character=switch_character,
            on_open_debug=open_debug,
            alternate_character="里想奈" if config.character == "fairy" else "Fairy",
            on_toggle_ocr=controller.toggle_ocr,
            on_restart_ocr=controller.restart_ocr,
            on_select_ocr_region=controller.select_ocr_region,
            on_reset_ocr_region=controller.reset_ocr_region,
            get_ocr_status=controller.ocr_status,
            on_chattiness=controller.set_chattiness,
            on_voice_volume=controller.set_voice_volume,
            on_close=controller.shutdown,
            on_stop=controller.stop_speaking,
            on_play_intro=controller.play_intro if config.character == 'fairy' else None,
            on_end_recording=controller.end_recording if config.character == 'fairy' else None,
            scale=config.ui.pet_scale,
            always_on_top=config.ui.always_on_top,
            chattiness=config.trigger.chattiness,
            voice_volume=config.voice.volume,
            mascot=config.ui.mascot,
            character_name=config.persona.name,
        )
        controller.attach(pet, service)
        controller.set_voice_volume(pet.voice_volume)
        if debug_port is not None:
            ensure_debug()
        if service is not None:
            service.set_chattiness(pet.chattiness)
            service.start()
        ocr.start()
        pet.root.after(120, controller.tick)
        pet.run()
    finally:
        if debug is not None:
            debug.stop()
        controller.shutdown()
    return next_game, next_character, debug.httpd.server_port if debug is not None else None
