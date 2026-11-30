-- 留言板
CREATE TABLE IF NOT EXISTS messages (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL,
  content    TEXT NOT NULL,
  ip_hash    TEXT NOT NULL,                           -- 只存哈希，用于限流
  created_at TEXT NOT NULL DEFAULT (datetime('now'))  -- UTC
);
CREATE INDEX IF NOT EXISTS idx_messages_ip_time ON messages (ip_hash, created_at);

-- 每日访问量（总访问 = 各天之和）
CREATE TABLE IF NOT EXISTS daily_visits (
  day   TEXT PRIMARY KEY,   -- YYYY-MM-DD
  count INTEGER NOT NULL DEFAULT 0
);
