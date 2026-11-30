from core.db import execute, one_row

TZ_OFFSET = "+8 hours"  # “今日访问”按东八区统计，按需修改

SQL_VISIT = f"""
INSERT INTO daily_visits (day, count) VALUES (date('now', '{TZ_OFFSET}'), 1)
ON CONFLICT(day) DO UPDATE SET count = count + 1
"""

SQL_STATS = f"""
SELECT
  COALESCE((SELECT SUM(count) FROM daily_visits), 0) AS total,
  COALESCE((SELECT count FROM daily_visits WHERE day = date('now', '{TZ_OFFSET}')), 0) AS today,
  (SELECT COUNT(*) FROM messages) AS messages
"""


async def get_stats(env):
    return await one_row(env, SQL_STATS)


def register(r):
    @r.get("/api/stats")
    async def stats(ctx):
        return await get_stats(ctx.env)

    @r.post("/api/visit")
    async def visit(ctx):
        await execute(ctx.env, SQL_VISIT)
        return await get_stats(ctx.env)
