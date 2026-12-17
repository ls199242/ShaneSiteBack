-- RAG 持久化（整合版）：历史演进迁移（手动同步加列、简化重建、入库重写）已合并为本文件。
-- rag_documents 是文档唯一事实来源：chunks 为原文切片 JSON 数组，长度必须等于 chunk_count。
-- 只有三个状态：ingesting 写入中（向量未确认）、indexed 可检索、deleting 删除中；
-- error 只记录失败文本，status_changed_at 是"超过 10 分钟未确认"判定（STALE_SECONDS）的唯一依据。
CREATE TABLE rag_documents (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  char_count INTEGER NOT NULL CHECK (char_count BETWEEN 1 AND 10000),
  chunk_count INTEGER NOT NULL CHECK (chunk_count BETWEEN 1 AND 32),
  chunks TEXT NOT NULL CHECK (json_valid(chunks) AND json_type(chunks) = 'array'),
  status TEXT NOT NULL CHECK (status IN ('ingesting', 'indexed', 'deleting')),
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  status_changed_at TEXT NOT NULL,
  last_synced_at TEXT
);
CREATE INDEX idx_rag_documents_status ON rag_documents (status);

-- 固定窗口的键只保存加盐 IP hash 或全站 scope，不保存明文 IP。
-- 键包含业务及分钟/日窗口；配额扣减原子执行，过期数据由仓储层显式清理。
CREATE TABLE rag_usage (
  key TEXT PRIMARY KEY,
  count INTEGER NOT NULL CHECK (count > 0),
  expires_at INTEGER NOT NULL
);
CREATE INDEX idx_rag_usage_exp ON rag_usage (expires_at);
