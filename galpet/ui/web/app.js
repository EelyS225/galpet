"use strict";

const state = {
  branches: {},
  session: "",
  game: "",
  branch: "*",
  tab: "turns",
  auto: true,
  loading: false,
  reloadRequested: false,
  renderedView: "",
  renderedHtml: "",
  selectedTurn: null,
  rows: {},
  traceEvents: [],
  memory: { limit: 1000, q: "", level: "" },
  recallQuery: "",
  status: "",
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];

let ocrEnabled = false;
let ocrBusy = false;
function renderOcr(data) {
  ocrEnabled = data.enabled;
  const button = $("#ocrToggle");
  button.textContent = data.enabled ? "暂停 OCR" : "开启 OCR";
  button.setAttribute("aria-pressed", String(data.enabled));
  button.disabled = false;
  const labels = { paused: "已暂停", waiting_window: "等待游戏启动", waiting_foreground: "等待游戏回到前台",
    loading: "加载模型中", scanning: "检测对话中", recorded: "已记录对话",
    no_dialogue: "未检测到姓名＋台词", stable_or_duplicate: "等待稳定 / 已过滤重复" };
  $("#ocrStatus").textContent = !data.enabled ? "OCR 已暂停"
    : data.workers.length ? data.workers.map(w => `${w.game_id}：${labels[w.state] || w.state}`).join(" · ")
    : "采集器未运行，可在桌宠右键菜单选择“重启 OCR 采集器”";
}
async function refreshOcr() {
  if (ocrBusy) return;
  ocrBusy = true;
  try { renderOcr(await api("/api/ocr")); }
  catch (err) { $("#ocrStatus").textContent = `OCR 状态读取失败：${err.message}`; $("#ocrToggle").disabled = true; }
  finally { ocrBusy = false; }
}
async function toggleOcr() {
  if (ocrBusy) return;
  ocrBusy = true;
  $("#ocrToggle").disabled = true;
  try {
    const response = await fetch("/api/ocr", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: !ocrEnabled }) });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || response.statusText);
    renderOcr(data);
  } catch (err) { $("#ocrStatus").textContent = `OCR 开关操作失败：${err.message}`; }
  finally { ocrBusy = false; $("#ocrToggle").disabled = false; }
}

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}
function clip(text, n = 160) {
  const value = String(text ?? "").replace(/\s+/g, " ").trim();
  return value.length > n ? value.slice(0, n) + "…" : value;
}
function fmtTime(ts) {
  if (!ts) return "-";
  const d = new Date(ts * 1000);
  return d.toLocaleString("zh-CN", { hour12: false });
}
function fmtClock(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
}
function badge(text, cls = "") { return `<span class="badge ${cls}">${esc(text)}</span>`; }
function pills(items) {
  return `<div class="pills">${items.map(([label, value]) =>
    `<span class="pill">${esc(label)} <b>${esc(value)}</b></span>`).join("")}</div>`;
}
function details(title, body, open = false) {
  return `<details ${open ? "open" : ""}><summary>${esc(title)}</summary><div class="inner">${body}</div></details>`;
}
function jsonBlock(value) {
  let text;
  try { text = typeof value === "string" ? value : JSON.stringify(value, null, 2); }
  catch { text = String(value); }
  return `<pre>${esc(text)}</pre>`;
}
function parseMaybeJson(value) {
  if (typeof value !== "string") return value;
  const s = value.trim();
  if (!s || !["[", "{"].includes(s[0])) return value;
  try { return JSON.parse(s); } catch { return value; }
}

async function api(path, params = {}) {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null) qs.set(k, v);
  }
  const url = path + (qs.toString() ? "?" + qs.toString() : "");
  const resp = await fetch(url, { cache: "no-store" });
  const data = await resp.json();
  if (!resp.ok || data.error) throw new Error(data.error || resp.statusText);
  return data;
}

async function fetchTrace() {
  const since = state.traceEvents.at(-1)?.id || 0;
  const data = await api("/api/trace", { since, limit: 1000 });
  if (data.session !== state.session) {
    window.location.reload();
    return null;
  }
  return state.traceEvents.concat(data.events).slice(-1000);
}

function matchesScope(event) {
  const d = event.data || {};
  if (d.game_id && state.game && d.game_id !== state.game) return false;
  if (state.branch !== "*" && d.branch_id && d.branch_id !== state.branch) return false;
  return true;
}

function buildTurns(events) {
  const turns = new Map();
  for (const event of events) {
    if (!matchesScope(event)) continue;
    const d = event.data || {};
    const tid = d.turn_id;
    if (!tid) continue;
    if (!turns.has(tid)) {
      turns.set(tid, { id: tid, start: null, generated: null, played: null, events: [] });
    }
    const turn = turns.get(tid);
    turn.events.push(event);
    if (event.kind === "turn_start") turn.start = d;
    if (event.kind === "turn_generated") turn.generated = d;
    if (event.kind === "stream_played") turn.played = d;
  }
  return [...turns.values()].sort((a, b) =>
    ((b.events[0]?.ts) || 0) - ((a.events[0]?.ts) || 0));
}

function turnSummary(turn) {
  const start = turn.start || {};
  const generated = turn.generated || {};
  const played = turn.played || {};
  const cancelled = turn.events.some((e) => e.kind === "stream_cancel");
  const error = played.error || generated.error || "";
  const spoken = played.delivered || generated.delivered || [];
  return {
    tool: start.tool || "-",
    trigger: start.trigger_kind || "-",
    user: start.user_text || start.trigger_reason || "（剧情触发）",
    latency: played.first_latency,
    spoken, cancelled, error,
    moves: generated.moves || [],
  };
}

function renderTurnList(turns) {
  if (!turns.length) return `<div class="empty">还没有对话轨迹。双击桌宠提问，或等待剧情触发回复。</div>`;
  return `<div class="scroll list" data-scroll-pane="turns">${turns.map((turn) => {
    const s = turnSummary(turn);
    const active = turn.id === state.selectedTurn ? "active" : "";
    const stateBadge = s.error ? badge("错误", "err")
      : s.cancelled ? badge("已取消", "warn")
      : s.spoken.length ? badge("已完成", "ok") : badge("进行中", "muted");
    return `<div class="turn ${active}" data-turn-id="${esc(turn.id)}" data-scroll-anchor="turn:${esc(turn.id)}">
      <div class="row1">
        <span class="time">${esc(fmtTime(turn.events[0]?.ts))}</span>
        <span>${stateBadge}</span>
      </div>
      <div class="user">${esc(clip(s.user, 110))}</div>
      <div class="meta">
        ${badge(s.trigger)} ${badge(s.tool)}
        ${s.latency ? badge(`首句 ${Number(s.latency).toFixed(2)}s`, "warn") : ""}
        ${badge(`${s.spoken.length} 句`)}
        ${s.moves.length ? badge(s.moves.join(" → "), "muted") : ""}
      </div>
    </div>`;
  }).join("")}</div>`;
}

function eventSummary(event) {
  const d = event.data || {};
  switch (event.kind) {
    case "turn_start":
      return `触发 ${d.trigger_kind} · 工具 ${d.tool} · ${clip(d.user_text || d.trigger_reason || "", 100)}`;
    case "fast_prompt": return `第一句提示词 · ${d.context_tokens || 0} tok`;
    case "fast_response": return "第一句模型原始输出";
    case "followup_prompt":
      return `补句 #${(d.index ?? 0) + 1} · 建议 ${d.suggested || "-"} · 工具${d.tools_enabled ? "开启" : "关闭"}`;
    case "llm_call":
      return `模型调用 · step ${d.step} · 工具 ${(d.tools || []).join(", ") || "-"}`;
    case "llm_response": {
      const msg = d.message || {};
      const calls = (msg.tool_calls || []).map((c) => c.function?.name).join(", ");
      return `模型返回${calls ? " · tool_calls: " + calls : ""}`;
    }
    case "tool_call":
      return `工具 ${d.name} · ${d.estimated_tokens || 0} tok`;
    case "followup_response":
      return `补句输出 · move=${d.parsed?.move || "-"} · ${clip(d.parsed?.say || "（空/结束）", 100)}`;
    case "utterance": return `说出口 · [${d.move || "-"}] ${clip(d.say, 140)}`;
    case "turn_generated":
      return `生成完成 · ${(d.moves || []).join(" → ") || "-"}`
        + (d.cancelled ? " · 已取消" : "") + (d.error ? " · " + d.error : "");
    case "stream_played":
      return `播放完成 · 首句 ${d.first_latency ? Number(d.first_latency).toFixed(2) + "s" : "-"}`
        + (d.error ? " · " + d.error : "");
    case "stream_cancel": return `取消播放 · 已说 ${(d.delivered || []).length} 句`;
    case "voice_bootstrap": return d.ready ? "语音服务已就绪" : `语音服务未就绪 ${d.error || ""}`;
    case "voice_warmup": return `语音预热 · ${d.seconds} 秒`;
    case "voice_synth": {
      const firstChunk = d.first_chunk_seconds == null ? "" : ` · 首块 ${d.first_chunk_seconds} 秒`;
      return `语音${d.cache_hit ? "命中缓存" : "合成"} · 排队 ${d.queue_seconds} 秒 · 处理 ${d.seconds} 秒${firstChunk}`;
    }
    case "voice_error": return `语音合成失败 · ${d.error || ""}`;
    case "voice_wait_timeout": return `等待语音超时 · ${clip(d.text, 40)}`;
    case "persist": return `写回记忆 · ${(d.spoken || []).length} 句`;
    case "compact_start":
      return `整理开始 · ${(d.event_ids || []).length} 条事件 · 输入 ${d.input_tokens || 0} tok · force=${d.force}`;
    case "compact_prompt": return "整理提示词（完整输入）";
    case "compact_response": return "整理模型原始输出";
    case "compact_commit": {
      const u = d.update || {};
      return `整理提交 · ${u.lines || 0} 句 · ${u.characters || 0} 人物 · ${u.facts || 0} 事实 · ${u.relationships || 0} 关联`;
    }
    case "compact_error": return `整理失败 · ${d.reason || ""}`;
    case "companion_compact_start": return `玩家档案整理 · 对话 ${d.from_id} → ${d.to_id} · 输入 ${d.input_tokens} tok`;
    case "companion_compact_commit": return `玩家档案提交 · ${d.changes} 项变动 · 已整理到 ${d.to_id}`;
    case "companion_compact_error": return `玩家档案整理失败 · ${d.reason || ""}`;
    case "rollup_start": return `章节累计开始 · ${d.scenes} 个场景`;
    case "rollup_prompt": return "章节累计提示词";
    case "rollup_response": return "章节累计模型输出";
    case "rollup_commit": return `章节累计提交 · ${clip(d.brief, 100)}`;
    case "rollup_error": return `章节累计失败 · ${d.reason || ""}`;
    case "worker_request": return `整理请求 ${d.force ? "(force)" : ""}${d.queued ? " · 已排队" : " · 合并到已有任务"}`;
    case "worker_task_start": return `整理任务开始 · force=${d.force}`;
    case "worker_task_end": return "整理任务结束";
    case "worker_batch": {
      const u = d.update || {};
      return `整理批次 #${d.batch} · ${u.lines || 0} 句 / ${u.characters || 0} 人物 / ${u.facts || 0} 事实`;
    }
    case "worker_error": return `整理任务错误 · ${d.reason || ""}`;
    case "event_ingested":
      return `采集 [${d.kind}] ${d.speaker ? d.speaker + ": " : ""}${clip(d.text || "", 100)}`;
    case "trigger": return `触发 ${d.kind} · ${Number(d.score || 0).toFixed(2)} · ${d.reason}`;
    case "stream_queued": return `回复入队 · ${d.trigger_kind} · ${d.turn_id}`;
    case "stream_finished": return `回复结束${d.error ? " · " + d.error : ""}`;
    case "adapter_start": return `适配器 ${d.status} · ${d.detail}`;
    case "live_error": return `live 错误 · ${d.reason}`;
    default: return event.kind;
  }
}

function eventDetail(event) {
  const d = event.data || {};
  if (event.kind === "fast_prompt" || event.kind === "followup_prompt"
      || event.kind === "compact_prompt" || event.kind === "rollup_prompt") {
    return details("system", jsonBlock(d.system || ""))
      + details("user / 输入", jsonBlock(d.user || ""), true);
  }
  if (event.kind === "llm_call") {
    return details("messages", jsonBlock(d.messages || []), true)
      + details("tools", jsonBlock(d.tools || []));
  }
  if (event.kind === "llm_response") {
    const msg = d.message || {};
    return details("message", jsonBlock(msg), true);
  }
  if (event.kind === "tool_call") {
    return details("参数", jsonBlock(d.args || {}), true)
      + details("结果", jsonBlock(d.result ?? ""), true);
  }
  if (event.kind === "utterance") {
    return `<div class="kv"><span class="k">say</span><span class="v">${esc(d.say)}</span>
      <span class="k">move / emotion</span><span class="v">${esc(d.move || "-")} / ${esc(d.emotion || "-")}</span></div>`;
  }
  return details("原始 JSON", jsonBlock(d));
}

function renderEvent(event, baseTs) {
  const offset = event.ts && baseTs ? `+${(event.ts - baseTs).toFixed(2)}s` : fmtClock(event.ts);
  return `<div class="event k-${esc(event.kind)}" data-scroll-anchor="event:${esc(event.id)}">
    <div class="head"><span class="ts">${esc(offset)}</span>${badge(event.kind)}</div>
    <div class="summary">${esc(eventSummary(event))}</div>
    ${eventDetail(event)}
  </div>`;
}

function renderTurnDetail(turn) {
  if (!turn) return `<div class="empty">从左侧选择一次对话</div>`;
  const start = turn.start || {};
  const baseTs = turn.events[0]?.ts;
  const s = turnSummary(turn);
  return `<div class="detail">
    <h2>对话轨迹 · ${esc(start.tool || "-")}</h2>
    <div class="kv">
      <span class="k">时间</span><span class="v">${esc(fmtTime(baseTs))}</span>
      <span class="k">游戏 / 路线</span><span class="v">${esc(start.game_id || "-")} / ${esc(start.branch_id || "-")}</span>
      <span class="k">触发</span><span class="v">${esc(start.trigger_kind || "-")} · ${esc(start.trigger_reason || "-")}</span>
      <span class="k">玩家问题</span><span class="v">${esc(start.user_text || "（无）")}</span>
      <span class="k">首句延迟</span><span class="v">${s.latency ? Number(s.latency).toFixed(2) + "s" : "-"}</span>
      <span class="k">推进链</span><span class="v">${esc(s.moves.join(" → ") || "-")}</span>
      <span class="k">说出口</span><span class="v">${s.spoken.map((x) => "「" + esc(x) + "」").join("<br>") || "-"}</span>
      ${s.error ? `<span class="k">错误</span><span class="v">${esc(s.error)}</span>` : ""}
    </div>
    ${turn.events.map((e) => renderEvent(e, baseTs)).join("")}
  </div>`;
}

function renderTurns(events) {
  const turns = buildTurns(events);
  if (state.selectedTurn && !turns.some((t) => t.id === state.selectedTurn)) {
    state.selectedTurn = turns[0]?.id || null;
  }
  if (!state.selectedTurn && turns.length) state.selectedTurn = turns[0].id;
  const selected = turns.find((t) => t.id === state.selectedTurn);
  return `<div class="split">
    <div class="panel"><h3>对话列表（${turns.length}）</h3>${renderTurnList(turns)}</div>
    <div class="panel"><h3>完整调用链</h3>${renderTurnDetail(selected)}</div>
  </div>`;
}

function renderCompaction(events, batches, cursors) {
  const relevant = events.filter((e) => matchesScope(e)
    && /^(compact_|companion_compact_|rollup_|worker_)/.test(e.kind));
  const batchRows = (batches.rows || []).map((r) => `<tr>
    <td>${r.id}</td><td>${r.from_event_id} → ${r.to_event_id}</td>
    <td>${r.input_tokens}</td><td>${r.output_tokens}</td><td>${esc(fmtTime(r.created_at))}</td>
  </tr>`).join("");
  const cursorRows = (cursors.rows || []).map((r) => `<tr>
    <td>${esc(r.branch_id)}</td><td>${r.last_event_id}</td><td>${r.last_seq}</td>
    <td>${esc(fmtTime(r.updated_at))}</td></tr>`).join("");
  return `<div class="grid2">
    <div class="panel"><h3>整理批次（memory_batches）</h3>
      <table><thead><tr><th>id</th><th>事件范围</th><th>输入 tok</th><th>输出 tok</th><th>时间</th></tr></thead>
      <tbody>${batchRows || `<tr><td colspan="5">暂无</td></tr>`}</tbody></table></div>
    <div class="panel"><h3>整理游标（memory_cursors）</h3>
      <table><thead><tr><th>branch</th><th>last_event_id</th><th>last_seq</th><th>更新时间</th></tr></thead>
      <tbody>${cursorRows || `<tr><td colspan="4">暂无</td></tr>`}</tbody></table></div>
  </div>
  <div class="panel" style="margin-top:12px"><h3>整理 / 章节累计调用链</h3>
    <div class="detail">${relevant.length
      ? relevant.map((e) => renderEvent(e, relevant[0].ts)).join("")
      : `<div class="empty">还没有整理轨迹</div>`}</div>
  </div>`;
}

const MEMORY_TABLES = {
  companion_memories: {
    title: "玩家档案（跨游戏，保留停用项）",
    columns: [["category", "类别"], ["memory_key", "属性"], ["content", "记住的内容"],
      ["importance", "重要度"], ["active", "启用"], ["source_turn_ids_json", "来源对话 ID"]],
  },
  companion_turns: {
    title: "最近 100 条陪伴对话原文",
    columns: [["id", "ID"], ["role", "说话人"], ["game_id", "游戏"], ["text", "内容"], ["created_at", "时间"]],
  },
  companion_memory_history: {
    title: "最近 100 条档案变更",
    columns: [["memory_id", "档案 ID"], ["action", "操作"], ["old_content", "之前"],
      ["new_content", "现在"], ["source_turn_ids_json", "来源对话 ID"]],
  },
  summaries: {
    title: "剧情记忆（场景 + 章节累计）",
    columns: [["level", "级别"], ["to_seq", "到 seq"], ["text", "简略"], ["detail", "详细"]],
    long: ["text", "detail", "meta_json"],
  },
  characters: {
    title: "人物档案（所有版本）",
    columns: [["name", "人物"], ["version_rank", "版本"], ["last_seen_seq", "最后 seq"],
      ["profile", "简略人设"], ["detail", "详细人设"], ["traits", "性格"], ["aliases_json", "别名"]],
    long: ["profile", "detail", "traits", "aliases_json", "relationships_json"],
  },
  facts: {
    title: "事实 / 伏笔 / 修正",
    columns: [["subject", "主体"], ["kind", "类型"], ["content", "内容"],
      ["importance", "重要度"], ["superseded_by", "被修正为"], ["last_seen_seq", "最后 seq"]],
    long: ["content", "evidence_json"],
  },
  events: {
    title: "原文事件（已采集）",
    columns: [["id", "id"], ["seq", "seq"], ["kind", "类型"], ["speaker", "说话人"],
      ["text", "文本"], ["scene_label", "场景"], ["page_no", "页"]],
    long: ["text", "choices_json", "sprites_json"],
  },
  memory_batches: {
    title: "整理批次",
    columns: [["id", "id"], ["from_event_id", "起始事件"], ["to_event_id", "结束事件"],
      ["input_tokens", "输入 tok"], ["output_tokens", "输出 tok"], ["created_at", "时间"]],
    long: [],
  },
  memory_cursors: {
    title: "整理游标",
    columns: [["branch_id", "branch"], ["last_event_id", "last_event_id"],
      ["last_seq", "last_seq"], ["updated_at", "更新时间"]],
    long: [],
  },
  cursors: {
    title: "已读游标",
    columns: [["branch_id", "branch"], ["last_event_id", "last_event_id"],
      ["last_seq", "last_seq"], ["updated_at", "更新时间"]],
    long: [],
  },
  branches: {
    title: "路线 / 分叉",
    columns: [["branch_key", "branch_key"], ["id", "id"], ["parent_id", "父路线"],
      ["fork_seq", "分叉 seq"], ["fork_event_id", "分叉 event"]],
    long: [],
  },
};

function rowAttributes(table, row, index) {
  const key = `${table}:${row.id ?? row.branch_id ?? index}`;
  return `data-table="${esc(table)}" data-index="${index}" data-scroll-anchor="${esc(key)}"`;
}

function renderTable(table, rows, limit) {
  const cfg = MEMORY_TABLES[table];
  const header = cfg.columns.map(([, label]) => `<th>${esc(label)}</th>`).join("");
  const body = rows.map((row, index) => {
    const cells = cfg.columns.map(([key]) => {
      let value = row[key];
      if (key.endsWith("_json")) value = parseMaybeJson(value);
      if (["text", "detail", "profile", "content", "say"].includes(key)) value = clip(value, 150);
      if (typeof value === "object") value = JSON.stringify(value);
      return `<td class="clip">${esc(value ?? "")}</td>`;
    }).join("");
    const hot = table === "characters" && row.version_rank === 1 ? "latest" : "";
    return `<tr ${rowAttributes(table, row, index)} class="${hot}">${cells}</tr>`;
  }).join("");
  return `<div class="panel"><h3>${esc(cfg.title)}（显示 ${rows.length} / 共 ${limit}）</h3>
    <div data-scroll-pane="${esc(table)}" style="overflow:auto;max-height:calc(100vh - 260px)">
      <table><thead><tr>${header}</tr></thead><tbody>${body || `<tr><td colspan="${cfg.columns.length}">暂无</td></tr>`}</tbody></table>
    </div></div>`;
}

function renderRowDetail(table, row) {
  if (!row) return `<div class="empty">点击一行查看完整字段</div>`;
  const pretty = {};
  for (const [key, value] of Object.entries(row)) {
    pretty[key] = parseMaybeJson(value);
  }
  const highlights = [];
  for (const key of ["text", "detail", "profile", "content", "say", "chapter", "scene"]) {
    if (row[key]) highlights.push(`<div class="kv"><span class="k">${esc(key)}</span><span class="v">${esc(row[key])}</span></div>`);
  }
  return `<div class="detail"><h2>${esc(table)}</h2>${highlights.join("")}${jsonBlock(pretty)}</div>`;
}

async function renderCompanion() {
  const data = await api("/api/companion");
  state.rows.companion_memories = data.memories || [];
  state.rows.companion_turns = data.turns || [];
  state.rows.companion_memory_history = data.history || [];
  return `<div class="panel"><h3>她记住了关于你的什么</h3>
    <p>稳定玩家档案跨游戏使用；最近对话只在相同游戏 / 路线、已读范围内参与回复。
    此页显示当前游戏保存的玩家与陪伴记录。点击记录可查看来源与完整字段。</p>
    ${pills([["待整理玩家发言", data.pending_user_turns], ["自动整理阈值", data.min_turns],
      ["已整理到对话 ID", data.cursor], ["陪伴上下文预算（估算 tok）", data.context_budget]])}
    <p>积累到阈值后在后台提炼；没有新档案时也会推进整理游标。旧偏好更新保留历史，停用项不再参与回复。
    档案最多展示 500 项，对话与修订各展示最近 100 条；完整记录保存在本地数据库。
    档案尚未生成时，最近对话仍可参与回复。</p></div>
    <div class="split" style="margin-top:12px"><div>
      ${["companion_memories", "companion_turns", "companion_memory_history"].map(table =>
        renderTable(table, state.rows[table], state.rows[table].length)).join("")}
    </div><div class="panel"><h3>记录详情</h3><div id="rowDetail">点击左侧记录查看</div></div></div>`;
}

async function renderRecall() {
  const toolbar = `<div class="toolbar"><input id="recallQuery" type="text" placeholder="例如：饼干为何回避别人？"
    value="${esc(state.recallQuery)}"><button id="recallBtn">预览检索</button>
    <span class="hint">仅本地读取，不调用模型、不消耗 API token。</span></div>`;
  if (!state.game || state.branch === "*") return toolbar + `<div class="empty">请选择具体游戏和路线。</div>`;
  const data = await api("/api/recall", {game: state.game, branch: state.branch, q: state.recallQuery});
  return toolbar + pills([["首句上下文（估算 tok）", data.fast_tokens],
    ["完整上下文（估算 tok）", data.full_tokens], ["已读 seq", data.cursor[1]]]) +
    `<div class="grid2"><div class="panel"><h3>首句实际可用记忆</h3>${jsonBlock(data.fast)}</div>
    <div class="panel"><h3>后续实际可用记忆</h3>${jsonBlock(data.full)}</div></div>
    <div class="panel" style="margin-top:12px"><h3>联想结果与检索方式</h3>
    <p>${esc(data.search_strategy)}</p>${details("命中记忆", jsonBlock(data.hits), true)}
    ${details("人物 / 物品 / 地点关联", jsonBlock(data.links), true)}
    ${details("SQLite 索引", jsonBlock(data.indexes))}
    <p>这里的预览遵守已读游标；其他原始记忆表页展示完整历史。Token 是保守估算，仅统计上下文，不含 system / 工具 / 输出。</p></div>`;
}

async function renderMemoryPage(table) {
  const params = {
    game: state.game, branch: state.branch, table,
    limit: state.memory.limit, offset: 0,
  };
  if (table === "events") params.q = state.memory.q;
  if (table === "summaries") params.level = state.memory.level;
  const data = await api("/api/memory", params);
  state.rows[table] = data.rows || [];
  const cfg = MEMORY_TABLES[table];
  const toolbar = `<div class="toolbar">
    ${table === "events" ? `<input id="eventQuery" type="text" placeholder="搜索台词/说话人/场景" value="${esc(state.memory.q)}">
      <button id="queryBtn" class="small">搜索</button>` : ""}
    ${table === "summaries" ? `<label>级别 <select id="levelFilter">
      <option value="" ${state.memory.level === "" ? "selected" : ""}>全部</option>
      <option value="scene" ${state.memory.level === "scene" ? "selected" : ""}>scene</option>
      <option value="chapter" ${state.memory.level === "chapter" ? "selected" : ""}>chapter</option>
    </select></label>` : ""}
    <label>最多 <select id="limitSelect">
      ${[100, 300, 1000, 2000].map((n) => `<option value="${n}" ${state.memory.limit === n ? "selected" : ""}>${n}</option>`).join("")}
    </select> 行</label>
    <span class="hint">调试视图不受已读游标限制，会显示该游戏/路线的全部记录。</span>
  </div>`;
  return `${toolbar}<div class="split">
    <div>${renderTable(table, data.rows || [], data.total)}</div>
    <div class="panel"><h3>记录详情</h3><div id="rowDetail">${renderRowDetail(table, (data.rows || [])[0])}</div></div>
  </div>`;
}

async function renderLinks() {
  const tables = ["associations", "predictions", "reactions"];
  const data = {};
  for (const table of tables) {
    data[table] = await api("/api/memory", {
      game: state.game, branch: state.branch, table, limit: state.memory.limit, offset: 0,
    });
    state.rows[table] = data[table].rows || [];
  }
  const assoc = state.rows.associations.map((r, i) => `<tr ${rowAttributes("associations", r, i)}>
    <td>${esc(r.source)}</td><td>${esc(r.relation)}</td><td>${esc(r.target)}</td>
    <td>${r.weight}</td><td>${r.evidence_seq}</td></tr>`).join("");
  const preds = state.rows.predictions.map((r, i) => `<tr ${rowAttributes("predictions", r, i)}>
    <td>${esc(clip(r.text, 120))}</td><td>${Number(r.confidence).toFixed(2)}</td>
    <td>${esc(r.outcome)}</td><td>${r.made_at_seq}</td><td>${esc(r.resolution || "")}</td></tr>`).join("");
  const reacts = state.rows.reactions.map((r, i) => `<tr ${rowAttributes("reactions", r, i)}>
    <td>${esc(clip(r.say, 120))}</td><td>${esc(r.emotion)}</td><td>${esc(r.trigger)}</td>
    <td>${r.at_seq}</td><td>${esc(fmtTime(r.created_at))}</td></tr>`).join("");
  return `<div class="split">
    <div>
      <div class="panel"><h3>关联 associations</h3><table><thead><tr><th>source</th><th>relation</th><th>target</th><th>weight</th><th>seq</th></tr></thead><tbody>${assoc || `<tr><td colspan="5">暂无</td></tr>`}</tbody></table></div>
      <div class="panel" style="margin-top:12px"><h3>预测 predictions</h3><table><thead><tr><th>文本</th><th>把握</th><th>结果</th><th>seq</th><th>验证</th></tr></thead><tbody>${preds || `<tr><td colspan="5">暂无</td></tr>`}</tbody></table></div>
      <div class="panel" style="margin-top:12px"><h3>反应 reactions</h3><table><thead><tr><th>说出口</th><th>情绪</th><th>触发</th><th>seq</th><th>时间</th></tr></thead><tbody>${reacts || `<tr><td colspan="5">暂无</td></tr>`}</tbody></table></div>
    </div>
    <div class="panel"><h3>记录详情</h3><div id="rowDetail"><div class="empty">点击任意一行查看完整字段</div></div></div>
  </div>`;
}

async function renderOps() {
  const tables = ["memory_batches", "memory_cursors", "cursors", "branches"];
  const data = {};
  for (const table of tables) {
    data[table] = await api("/api/memory", {
      game: state.game, branch: state.branch, table, limit: 500, offset: 0,
    });
    state.rows[table] = data[table].rows || [];
  }
  return `<div class="split">
    <div>${tables.map((table) => renderTable(table, state.rows[table], data[table].total)).join("")}</div>
    <div class="panel"><h3>记录详情</h3><div id="rowDetail"><div class="empty">点击一行查看完整字段</div></div></div>
  </div>`;
}

function renderRawTrace(events) {
  return `<div class="panel"><h3>原始 trace（最近 ${events.length} 条）</h3><div class="detail">
    ${events.slice().reverse().map((e) => renderEvent(e, e.ts)).join("") || `<div class="empty">暂无轨迹</div>`}
  </div></div>`;
}

async function renderOverview() {
  try {
    const data = await api("/api/overview", { game: state.game, branch: state.branch });
    const c = data.counts || {};
    const mc = (data.memory_cursors || [])[0];
    const rc = (data.cursors || [])[0];
    return pills([
      ["事件", c.events ?? 0], ["摘要", c.summaries ?? 0],
      ["人物版本", c.character_versions ?? 0], ["事实", c.facts ?? 0],
      ["关联", c.associations ?? 0], ["预测", c.predictions ?? 0],
      ["反应", c.reactions ?? 0], ["整理批次", c.memory_batches ?? 0],
      ["待整理", data.pending_events ?? "-"],
      ["已读游标", rc ? rc.last_seq : "-"],
      ["整理游标", mc ? mc.last_seq : "-"],
    ]);
  } catch (err) {
    return `<div class="hint">概览加载失败：${esc(err.message)}</div>`;
  }
}

function viewKey() {
  const { tab, branch, memory, recallQuery } = state;
  return JSON.stringify([tab, branch, memory.level, memory.q, memory.limit, recallQuery]);
}

function scrollPanes(content) {
  return [content, ...content.querySelectorAll("[data-scroll-pane]")];
}

function detailKey(detail) {
  const anchor = detail.closest("[data-scroll-anchor]")?.dataset.scrollAnchor;
  return `${anchor || ""}:${detail.firstElementChild.textContent}`;
}

function updateContent(html, view) {
  const sameView = state.renderedView === view;
  if (sameView && state.renderedHtml === html) return;

  const content = $("#content");
  const positions = new Map();
  const disclosures = new Map();
  const rowDetail = sameView ? $("#rowDetail") : null;
  const selectedRow = rowDetail?.dataset.selectedRow;
  const rowPreview = rowDetail?.querySelector("pre");
  const previewScroll = [rowPreview?.scrollLeft ?? 0, rowPreview?.scrollTop ?? 0];
  if (sameView) {
    for (const pane of scrollPanes(content)) {
      const y = pane.getBoundingClientRect().top;
      const anchor = pane.scrollTop > 0 && [...pane.querySelectorAll("[data-scroll-anchor]")].find(
        row => row.closest("[data-scroll-pane]") === pane && row.getBoundingClientRect().bottom > y);
      positions.set(pane.dataset.scrollPane, {
        top: pane.scrollTop, left: pane.scrollLeft,
        anchor: anchor ? anchor.dataset.scrollAnchor : null,
        offset: anchor ? anchor.getBoundingClientRect().top - y : 0,
      });
    }
    for (const detail of content.querySelectorAll("details")) {
      const pre = detail.querySelector("pre");
      disclosures.set(detailKey(detail), { open: detail.open, top: pre?.scrollTop, left: pre?.scrollLeft });
    }
  }

  content.innerHTML = html;
  if (selectedRow) {
    const row = content.querySelector(`tr[data-scroll-anchor="${CSS.escape(selectedRow)}"]`);
    if (row) {
      showRowDetail(row);
      $("#rowDetail pre")?.scrollTo(...previewScroll);
    }
  }
  for (const detail of content.querySelectorAll("details")) {
    const saved = disclosures.get(detailKey(detail));
    if (!saved) continue;
    detail.open = saved.open;
    detail.querySelector("pre")?.scrollTo(saved.left ?? 0, saved.top ?? 0);
  }
  for (const pane of scrollPanes(content)) {
    const saved = positions.get(pane.dataset.scrollPane);
    if (!saved) continue;
    pane.scrollTo(saved.left, saved.top);
    const anchor = saved.anchor && pane.querySelector(`[data-scroll-anchor="${CSS.escape(saved.anchor)}"]`);
    if (anchor) {
      pane.scrollTop += anchor.getBoundingClientRect().top - pane.getBoundingClientRect().top - saved.offset;
    }
  }
  if (!sameView) content.scrollTop = 0;
  state.renderedView = view;
  state.renderedHtml = html;
  bindContent();
}

async function load(options = {}) {
  if (state.loading) {
    if (!options.quiet) state.reloadRequested = true;
    return;
  }
  if (options.quiet && document.activeElement?.matches("input[type=text], select")) return;
  state.loading = true;
  try {
    const events = await fetchTrace();
    if (!events) return;
    state.traceEvents = events;
    const view = viewKey();
    const lastId = events.length ? events[events.length - 1].id : 0;
    const sig = JSON.stringify([view, state.selectedTurn, lastId]);
    if (options.quiet && sig === state.lastSig && ["turns", "trace", "recall"].includes(state.tab)) {
      state.status = `无新事件 · ${fmtClock(Date.now() / 1000)}`;
      $("#statusText").textContent = state.status;
      return;
    }
    const overview = await renderOverview();
    let body = "";
    if (state.tab === "turns") {
      body = renderTurns(events);
    } else if (state.tab === "companion") {
      body = await renderCompanion();
    } else if (state.tab === "recall") {
      body = await renderRecall();
    } else if (state.tab === "compaction") {
      const batches = await api("/api/memory", { game: state.game, branch: state.branch, table: "memory_batches", limit: 500 });
      const cursors = await api("/api/memory", { game: state.game, branch: state.branch, table: "memory_cursors", limit: 50 });
      body = renderCompaction(events, batches, cursors);
    } else if (state.tab === "links") {
      body = await renderLinks();
    } else if (state.tab === "ops") {
      body = await renderOps();
    } else if (state.tab === "trace") {
      body = renderRawTrace(events.filter(matchesScope));
    } else if (MEMORY_TABLES[state.tab]) {
      body = await renderMemoryPage(state.tab);
    }
    if (view !== viewKey()) return;
    updateContent(overview + body, view);
    state.lastSig = JSON.stringify([view, state.selectedTurn, lastId]);
    state.status = `已更新 ${fmtClock(Date.now() / 1000)} · 轨迹 ${events.length} 条`;
    $("#statusText").textContent = state.status;
  } catch (err) {
    if (!options.quiet || !state.renderedView) {
      updateContent(`<div class="empty">加载失败：${esc(err.message)}</div>`, "");
      state.lastSig = "";
    }
    $("#statusText").textContent = "错误：" + err.message;
  } finally {
    state.loading = false;
    if (state.reloadRequested) {
      state.reloadRequested = false;
      load();
    }
  }
}

function showRowDetail(el) {
  const table = el.dataset.table;
  const row = (state.rows[table] || [])[Number(el.dataset.index)];
  const pane = $("#rowDetail");
  if (pane) {
    pane.dataset.selectedRow = el.dataset.scrollAnchor;
    pane.innerHTML = renderRowDetail(table, row);
  }
}

function bindContent() {
  const recallQuery = $("#recallQuery");
  const recall = () => { state.recallQuery = recallQuery.value.trim(); load(); };
  $("#recallBtn")?.addEventListener("click", recall);
  recallQuery?.addEventListener("keydown", ev => { if (ev.key === "Enter") recall(); });
  $$("#content .turn").forEach((el) => el.addEventListener("click", () => {
    state.selectedTurn = el.dataset.turnId;
    load();
  }));
  $$("#content tr[data-table]").forEach((el) => el.addEventListener("click", () => {
    showRowDetail(el);
  }));
  const q = $("#eventQuery");
  if (q) {
    q.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") { state.memory.q = q.value.trim(); load(); }
    });
    $("#queryBtn")?.addEventListener("click", () => { state.memory.q = q.value.trim(); load(); });
  }
  $("#levelFilter")?.addEventListener("change", (ev) => {
    state.memory.level = ev.target.value; load();
  });
  $("#limitSelect")?.addEventListener("change", (ev) => {
    state.memory.limit = Number(ev.target.value); load();
  });
}

function fillBranches() {
  const select = $("#branchSelect");
  const branches = state.branches[state.game] || [];
  const main = branches.find((b) => b.branch_key === "main") || branches[0];
  const options = [`<option value="*">全部路线</option>`]
    .concat(branches.map((b) =>
      `<option value="${esc(b.id)}">${esc(b.branch_key)} · ${esc(b.id.slice(0, 8))}</option>`));
  select.innerHTML = options.join("");
  state.branch = main ? main.id : "*";
  select.value = state.branch;
}

function bindControls() {
  $("#ocrToggle").addEventListener("click", toggleOcr);
  refreshOcr();
  setInterval(refreshOcr, 2000);
  $$("#tabs button").forEach((btn) => btn.addEventListener("click", () => {
    state.tab = btn.dataset.tab;
    state.selectedTurn = null;
    state.memory.level = "";
    $$("#tabs button").forEach((b) => b.classList.toggle("active", b === btn));
    load();
  }));
  $("#branchSelect").addEventListener("change", (ev) => {
    state.branch = ev.target.value;
    state.selectedTurn = null;
    load();
  });
  $("#refreshBtn").addEventListener("click", () => load());
  $("#autoRefresh").addEventListener("change", (ev) => { state.auto = ev.target.checked; });
  setInterval(() => { if (state.auto) load({ quiet: true }); }, 2200);
}

async function init() {
  try {
    const data = await api("/api/games");
    const game = data.games[0];
    if (!game) throw new Error("当前游戏尚未初始化");
    state.session = data.session;
    state.game = game.id;
    state.branches = data.branches || {};
    $("#gameTitle").textContent = game.title || game.id;
    fillBranches();
    bindControls();
    await load();
  } catch (err) {
    $("#content").innerHTML = `<div class="empty">无法连接调试接口：${esc(err.message)}</div>`;
    $("#statusText").textContent = "离线";
  }
}

document.addEventListener("DOMContentLoaded", init);
