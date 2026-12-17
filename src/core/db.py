import json

def to_py(value):
    """D1 返回的是 JS 对象，经 JSON 中转转成 Python 数据；本地替身可直接返回容器。"""
    if value is None or isinstance(value, (dict, list, str, int, float, bool)):
        return value
    from js import JSON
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


async def batch(env, statements):
    """在 D1 原子批次中执行参数化语句；零行更新仍成功，调用者须绑定后续条件。"""
    prepared = []
    for sql, args in statements:
        stmt = env.DB.prepare(sql)
        prepared.append(stmt.bind(*args) if args else stmt)
    # Worker 需要真实 JS Array；本地替身直接接收 Python list。
    if hasattr(env.DB, "to_py"):
        from pyodide.ffi import to_js
        prepared = to_js(prepared)
    results = to_py(await env.DB.batch(prepared))
    return [result.get("results", []) for result in results]
