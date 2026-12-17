"""RAG 文档仓储：直接 INSERT/UPDATE/DELETE，不做凭据或租约追踪。

状态迁移只有一个入口 mark；条件更新返回行或 None，供调用方识别并发变化。
"""
import json
from datetime import datetime, timezone

from core.db import all_rows, one_row, execute

SUMMARY_FIELDS = ("id, title, char_count, chunk_count, status, error, "
                  "created_at, updated_at, status_changed_at, last_synced_at")


def timestamp(now):
    """将 Unix 秒数转成秒精度的 UTC ISO 时间字符串。"""
    return datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def decode(row):
    if row is not None and isinstance(row.get("chunks"), str):
        row["chunks"] = json.loads(row["chunks"])
    return row


class Repository:
    def __init__(self, env):
        self.env = env

    async def insert(self, doc_id, title, text, chunks, now):
        """落库即 ingesting；D1 失败由调用方直接报错。"""
        moment = timestamp(now)
        return decode(await one_row(self.env, """
            INSERT INTO rag_documents
              (id, title, char_count, chunk_count, chunks, status,
               created_at, updated_at, status_changed_at)
            VALUES (?, ?, ?, ?, ?, 'ingesting', ?, ?, ?)
            RETURNING *
            """, doc_id, title, len(text), len(chunks), json.dumps(chunks, ensure_ascii=False),
            moment, moment, moment))

    async def get(self, doc_id):
        return decode(await one_row(self.env, "SELECT * FROM rag_documents WHERE id = ?", doc_id))

    async def list(self):
        return await all_rows(self.env,
            f"SELECT {SUMMARY_FIELDS} FROM rag_documents ORDER BY created_at DESC, id")

    async def indexed(self, ids):
        """检索候选只接受 indexed 文档；残留向量由此挡在回答之外。"""
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = await all_rows(self.env,
            f"SELECT * FROM rag_documents WHERE status = 'indexed' AND id IN ({placeholders})", *ids)
        return {row["id"]: decode(row) for row in rows}

    async def mark(self, doc_id, status, error=None, from_status=None, synced=False, now=0):
        """状态迁移唯一入口；同状态重标（如同步确认）不重置 status_changed_at 计时，
        from_status 不符（并发已变化）返回 None，不做任何覆盖。
        error=None 表示清空错误，from_status=None 表示不校验当前状态；
        两者一律拼进 SQL 字面量——Pyodide 会把 Python None 转成 JS undefined，
        而 D1 bind() 拒绝 undefined，所以 None 不允许进入绑定参数。"""
        moment = timestamp(now or datetime.now(timezone.utc).timestamp())
        error_sql = "error = NULL" if error is None else "error = ?"
        guard_sql = "" if from_status is None else " AND status = ?"
        sql = f"""
            UPDATE rag_documents SET status = ?, {error_sql}, updated_at = ?,
              status_changed_at = CASE WHEN status = ? THEN status_changed_at ELSE ? END,
              last_synced_at = CASE WHEN ? THEN ? ELSE last_synced_at END
            WHERE id = ?{guard_sql} RETURNING *
        """
        args = [status]
        if error is not None:
            args.append(error)
        args += [moment, status, moment, int(synced), moment, doc_id]
        if from_status is not None:
            args.append(from_status)
        return decode(await one_row(self.env, sql, *args))

    async def begin_delete(self, doc_id, now):
        """置 deleting 并重置计时；重复调用即重试删除，重新提交远端删除。"""
        return decode(await one_row(self.env, """
            UPDATE rag_documents SET status = 'deleting', error = NULL, updated_at = ?,
              status_changed_at = ?, last_synced_at = NULL
            WHERE id = ? RETURNING *
            """, timestamp(now), timestamp(now), doc_id))

    async def remove_row(self, doc_id):
        """仅在仍为 deleting 时物理删除，返回是否移除。"""
        return bool(await one_row(self.env,
            "DELETE FROM rag_documents WHERE id = ? AND status = 'deleting' RETURNING id", doc_id))

    async def consume(self, key, limit, expires_at):
        """在同一语句中递增并检查固定窗口限额。"""
        return await one_row(self.env, """
            INSERT INTO rag_usage (key, count, expires_at) VALUES (?, 1, ?)
            ON CONFLICT(key) DO UPDATE SET count = count + 1 WHERE count < ? RETURNING count
            """, key, expires_at, limit)

    async def cleanup_usage(self, now):
        """请求触发的有界配额清理，无后台任务。"""
        if await self.consume(f"cleanup:{now // 3600}", 1, (now // 3600 + 2) * 3600):
            await execute(self.env, """DELETE FROM rag_usage WHERE key IN
                (SELECT key FROM rag_usage WHERE expires_at <= ? ORDER BY expires_at LIMIT 500)
                """, now)
