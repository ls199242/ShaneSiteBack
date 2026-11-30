import json

from js import JSON


def to_py(value):
    """D1 返回的是 JS 对象，经 JSON 中转转成 Python 数据。"""
    if value is None:
        return None
    return json.loads(JSON.stringify(value))


async def all_rows(env, sql, *args):
    """执行 SQL（参数用 ? 占位），返回 list[dict]。INSERT/DELETE 配合 RETURNING 也走这里。"""
    stmt = env.DB.prepare(sql)
    if args:
        stmt = stmt.bind(*args)
    res = await stmt.all()
    return to_py(res.results) or []


async def one_row(env, sql, *args):
    rows = await all_rows(env, sql, *args)
    return rows[0] if rows else None


async def execute(env, sql, *args):
    stmt = env.DB.prepare(sql)
    if args:
        stmt = stmt.bind(*args)
    await stmt.run()
