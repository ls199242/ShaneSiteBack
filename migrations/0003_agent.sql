-- Agent 模块限流持久化：固定窗口计数，结构与 rag_usage 一致。
-- 键只保存加盐 IP hash 或全站 scope，不保存明文 IP；配额扣减原子执行，
-- 过期数据由仓储层在请求内显式清理。
CREATE TABLE agent_usage (
  key TEXT PRIMARY KEY,
  count INTEGER NOT NULL CHECK (count > 0),
  expires_at INTEGER NOT NULL
);
CREATE INDEX idx_agent_usage_exp ON agent_usage (expires_at);
