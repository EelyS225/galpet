PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS games (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    engine TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL REFERENCES games(id),
    started_at REAL NOT NULL,
    ended_at REAL,
    branch_id TEXT
);

CREATE TABLE IF NOT EXISTS branches (
    id TEXT PRIMARY KEY,
    game_id TEXT NOT NULL REFERENCES games(id),
    branch_key TEXT NOT NULL,
    parent_id TEXT REFERENCES branches(id),
    created_at REAL NOT NULL,
    UNIQUE (game_id, branch_key)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL REFERENCES games(id),
    session_id TEXT NOT NULL,
    branch_id TEXT NOT NULL REFERENCES branches(id),
    seq INTEGER NOT NULL,
    ts REAL NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    speaker TEXT,
    text TEXT,
    text_hash TEXT NOT NULL,
    scene_label TEXT,
    page_no INTEGER,
    choices_json TEXT,
    sprites_json TEXT,
    bg TEXT,
    bgm TEXT,
    waiting_input INTEGER,
    created_at REAL NOT NULL,
    UNIQUE (game_id, branch_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_events_game_branch_seq
    ON events (game_id, branch_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_game_ts
    ON events (game_id, ts);
CREATE INDEX IF NOT EXISTS idx_events_text_hash
    ON events (game_id, branch_id, text_hash);

-- 数据库触发器也拒绝将旁白写入 OCR 记录。
CREATE TRIGGER IF NOT EXISTS reject_ocr_narrator
BEFORE INSERT ON events
WHEN lower(NEW.source) LIKE '%ocr%' AND NEW.kind='line'
 AND (trim(coalesce(NEW.speaker,''))='' OR trim(NEW.speaker)='旁白')
BEGIN
    SELECT RAISE(ABORT, 'OCR requires a named speaker');
END;

-- 清理审计只保留编号、类型和时间，不备份删除的原文。
CREATE TABLE IF NOT EXISTS raw_event_deletions (
    event_id INTEGER PRIMARY KEY,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    category TEXT NOT NULL,
    duplicate_of INTEGER,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_event_reviews (
    event_id INTEGER PRIMARY KEY,
    reviewed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cursors (
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    last_event_id INTEGER NOT NULL DEFAULT 0,
    last_seq INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (game_id, branch_id)
);

CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    level TEXT NOT NULL,
    from_seq INTEGER NOT NULL,
    to_seq INTEGER NOT NULL,
    text TEXT NOT NULL,
    meta_json TEXT,
    tokens INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summaries_scope
    ON summaries (game_id, branch_id, level, to_seq);

CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'plot',
    content TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.7,
    importance REAL NOT NULL DEFAULT 0.5,
    evidence_json TEXT,
    first_seen_seq INTEGER NOT NULL,
    last_seen_seq INTEGER NOT NULL,
    last_event_id INTEGER,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facts_subject
    ON facts (game_id, branch_id, subject, last_seen_seq);

CREATE TABLE IF NOT EXISTS characters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    name TEXT NOT NULL,
    aliases_json TEXT,
    profile TEXT,
    traits TEXT,
    relationships_json TEXT,
    first_seen_seq INTEGER NOT NULL,
    last_seen_seq INTEGER NOT NULL,
    last_event_id INTEGER,
    created_at REAL NOT NULL,
    UNIQUE (game_id, branch_id, name)
);

CREATE TABLE IF NOT EXISTS relationships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    a TEXT NOT NULL,
    b TEXT NOT NULL,
    label TEXT NOT NULL,
    evidence_seq INTEGER NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    text TEXT NOT NULL,
    confidence REAL NOT NULL,
    evidence_json TEXT,
    made_at_seq INTEGER NOT NULL,
    resolved_at_seq INTEGER,
    outcome TEXT NOT NULL DEFAULT 'open',
    resolution TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS reactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    say TEXT NOT NULL,
    emotion TEXT,
    at_seq INTEGER NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS associations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    source TEXT NOT NULL,
    relation TEXT NOT NULL,
    target TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    evidence_seq INTEGER NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (game_id, branch_id, source, relation, target)
);
CREATE INDEX IF NOT EXISTS idx_associations_source
    ON associations (game_id, branch_id, source, weight);

CREATE TABLE IF NOT EXISTS memory_cursors (
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    last_event_id INTEGER NOT NULL DEFAULT 0,
    last_seq INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (game_id, branch_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 已压缩删除的原文水位，用来标记已清理的原文范围。
CREATE TABLE IF NOT EXISTS retention_cursors (
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    pruned_seq INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(game_id, branch_id)
);

CREATE TABLE IF NOT EXISTS memory_turn_counters (
    game_id TEXT NOT NULL, branch_id TEXT NOT NULL, turns INTEGER NOT NULL DEFAULT 0,
    read_events INTEGER NOT NULL DEFAULT 0,
    read_scenes INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(game_id, branch_id)
);
CREATE TABLE IF NOT EXISTS memory_usage (
    game_id TEXT NOT NULL, branch_id TEXT NOT NULL, kind TEXT NOT NULL, ref_id INTEGER NOT NULL,
    last_hit_turn INTEGER NOT NULL, hits INTEGER NOT NULL DEFAULT 0,
    last_hit_clock INTEGER,
    PRIMARY KEY(game_id, branch_id, kind, ref_id)
);
-- 只有模型明确引用过的记忆才算“使用”，用于遗忘衰减和重要人物判定。
CREATE TABLE IF NOT EXISTS memory_citations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL, branch_id TEXT NOT NULL, turn_id TEXT NOT NULL,
    kind TEXT NOT NULL, ref_id INTEGER NOT NULL, created_at REAL NOT NULL,
    UNIQUE(game_id, branch_id, turn_id, kind, ref_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_citations_scope
    ON memory_citations(game_id, branch_id, created_at);
CREATE TABLE IF NOT EXISTS memory_counted_turns (
    game_id TEXT NOT NULL, branch_id TEXT NOT NULL, turn_id TEXT NOT NULL, turn_no INTEGER NOT NULL,
    PRIMARY KEY(game_id, branch_id, turn_id)
);
-- 超限时保存本轮目标；后续批次已回到硬上限内时撤销目标，停止清理。
CREATE TABLE IF NOT EXISTS memory_retention_targets (
    game_id TEXT NOT NULL, branch_id TEXT NOT NULL, category TEXT NOT NULL, target INTEGER NOT NULL,
    PRIMARY KEY(game_id, branch_id, category)
);
CREATE TABLE IF NOT EXISTS pruned_event_ranges (
    game_id TEXT NOT NULL, branch_id TEXT NOT NULL, from_seq INTEGER NOT NULL, to_seq INTEGER NOT NULL,
    PRIMARY KEY(game_id, branch_id, from_seq)
);

-- 人物档案保留每次修订；回退时选择当时可见的版本。
CREATE TABLE IF NOT EXISTS character_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    name TEXT NOT NULL,
    aliases_json TEXT,
    profile TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    traits TEXT,
    relationships_json TEXT,
    first_seen_seq INTEGER NOT NULL,
    last_seen_seq INTEGER NOT NULL,
    last_event_id INTEGER,
    created_at REAL NOT NULL,
    UNIQUE(game_id, branch_id, name, last_seen_seq)
);
CREATE INDEX IF NOT EXISTS idx_character_versions_scope
    ON character_versions(game_id, branch_id, name, last_seen_seq);

CREATE TABLE IF NOT EXISTS memory_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    from_event_id INTEGER NOT NULL,
    to_event_id INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(game_id, branch_id, to_event_id)
);

-- 修正只作用于当前分支，旧事实仍能在历史游标下读取。
CREATE TABLE IF NOT EXISTS fact_supersessions (
    game_id TEXT NOT NULL,
    branch_id TEXT NOT NULL,
    fact_id INTEGER NOT NULL REFERENCES facts(id),
    replacement_id INTEGER NOT NULL REFERENCES facts(id),
    evidence_seq INTEGER NOT NULL,
    PRIMARY KEY(game_id, branch_id, fact_id, evidence_seq)
);

-- 玩家与桌宠的对话随游戏数据库保存。
CREATE TABLE IF NOT EXISTS companion_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user','pet')),
    ordinal INTEGER NOT NULL DEFAULT 0,
    game_id TEXT NOT NULL DEFAULT '',
    branch_id TEXT NOT NULL DEFAULT '',
    at_seq INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(turn_id, role, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_companion_turns_recent
    ON companion_turns(id DESC);
CREATE INDEX IF NOT EXISTS idx_companion_turns_game
    ON companion_turns(game_id, branch_id, id DESC);

-- 经过批量整理的稳定玩家信息；按 category/key 更新，保留修订历史。
CREATE TABLE IF NOT EXISTS companion_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    memory_key TEXT NOT NULL,
    content TEXT NOT NULL,
    importance REAL NOT NULL DEFAULT 0.5,
    source_turn_ids_json TEXT NOT NULL DEFAULT '[]',
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(category, memory_key)
);
CREATE INDEX IF NOT EXISTS idx_companion_memories_active
    ON companion_memories(active, importance DESC, updated_at DESC);

CREATE TABLE IF NOT EXISTS companion_memory_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    old_content TEXT NOT NULL DEFAULT '',
    new_content TEXT NOT NULL DEFAULT '',
    source_turn_ids_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_companion_memory_history_memory
    ON companion_memory_history(memory_id, id DESC);

CREATE TABLE IF NOT EXISTS companion_memory_cursor (
    id INTEGER PRIMARY KEY CHECK(id=1),
    last_turn_id INTEGER NOT NULL DEFAULT 0,
    last_attempt_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
