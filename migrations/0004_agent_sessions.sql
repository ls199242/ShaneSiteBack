-- Agent 会话与对话轮持久化：D1 强一致存储，取代原 AGENT_KV 的会话记忆。
-- 会话表存标题与 running_run_id 锚点（进行中的运行）；轮次表以 run_id 为主键独立成行，
-- steps 存 JSON 字符串，仓储层负责裁剪仅保留最近 50 轮；时间一律 UTC ISO 字符串。
CREATE TABLE agent_sessions (
  slug TEXT NOT NULL,
  user_hash TEXT NOT NULL,
  session_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  running_run_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (slug, user_hash, session_id)
);
CREATE INDEX idx_agent_sessions_list ON agent_sessions (slug, user_hash, updated_at);

CREATE TABLE agent_turns (
  run_id TEXT PRIMARY KEY,
  slug TEXT NOT NULL,
  user_hash TEXT NOT NULL,
  session_id TEXT NOT NULL,
  question TEXT NOT NULL,
  answer TEXT NOT NULL,
  steps TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL
);
CREATE INDEX idx_agent_turns_session ON agent_turns (slug, user_hash, session_id, created_at);
