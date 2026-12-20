"""Agent 限流仓储：agent_usage 表上的固定窗口配额操作，不做其他持久化。"""
from core.db import execute, one_row


class Repository:
    """保存环境引用即可工作，初始化不访问数据库。"""

    def __init__(self, env):
        self.env = env

    async def consume(self, key, limit, expires_at):
        """在同一语句中递增并检查固定窗口限额。"""
        return await one_row(self.env, """
            INSERT INTO agent_usage (key, count, expires_at) VALUES (?, 1, ?)
            ON CONFLICT(key) DO UPDATE SET count = count + 1 WHERE count < ? RETURNING count
            """, key, expires_at, limit)

    async def cleanup_usage(self, now):
        """请求触发的有界配额清理，无后台任务。"""
        if await self.consume(f"cleanup:{now // 3600}", 1, (now // 3600 + 2) * 3600):
            await execute(self.env, """DELETE FROM agent_usage WHERE key IN
                (SELECT key FROM agent_usage WHERE expires_at <= ? ORDER BY expires_at LIMIT 500)
                """, now)
