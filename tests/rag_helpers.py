"""本地 SQLite D1 和可控上游替身，执行真实仓储 SQL，不连接 Cloudflare。

SQLiteD1 复现 prepare/bind/all/run/batch 与原子回滚；FakeProviders 显式控制可见性、
故障和暂停点；Harness 支持后台向量任务立即执行或手动收集执行。
"""
import asyncio
import copy
from pathlib import Path
import sqlite3
import sys
from types import ModuleType, SimpleNamespace
import uuid
import weakref

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
# 标准库测试只需 HttpError；Response/DurableObject 给可构造替身，业务模块仍使用真实实现。
if "workers" not in sys.modules:
    workers = ModuleType("workers")

    class _StubResponse:
        """可构造的 Response 替身：记录 body/status/headers 供断言。"""

        def __init__(self, body="", status=200, headers=None):
            self.body, self.status, self.headers = body, status, headers or {}

    class _StubDurableObject:
        """DurableObject 基类替身：直接保存 ctx/env，离线测试 DO 子类逻辑。"""

        def __init__(self, ctx, env):
            self.ctx, self.env = ctx, env

    workers.Response = _StubResponse
    workers.DurableObject = _StubDurableObject
    sys.modules["workers"] = workers

from modules.rag.config import Settings
from modules.rag.repository import Repository
from modules.rag.service import RagService


class Statement:
    def __init__(self, db, sql, args=()):
        self.db, self.sql, self.args = db, sql, args

    def bind(self, *args):
        # 与真实 D1 对齐：bind 不接受 undefined，而 Pyodide 会把 Python None 转成 undefined。
        # 仓储层必须用 SQL 字面量表达 NULL；任何 None 进入绑定都是要修的缺陷。
        if any(arg is None for arg in args):
            raise TypeError("SQL 参数包含 None：D1 bind() 拒绝 undefined，请改用 SQL 字面量")
        return Statement(self.db, self.sql, args)

    async def all(self):
        return SimpleNamespace(results=self.db.execute(self.sql, self.args))

    async def run(self):
        return await self.all()


class SQLiteD1:
    """真实 SQLite 执行迁移/SQL；failure 可在指定语句之后抛错验证事务回滚。"""
    def __init__(self, migrate=True):
        self.connection = sqlite3.connect(":memory:", isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self._close = weakref.finalize(self, self.connection.close)
        self.statements = []
        self.fail_sql = None
        self.before_batch = None
        if migrate:
            self.migrate()

    def migrate(self, name=None):
        for path in sorted((ROOT / "migrations").glob("*.sql")):
            if name is None or path.name == name:
                self.connection.executescript(path.read_text())

    def prepare(self, sql):
        return Statement(self, sql)

    def execute(self, sql, args=()):
        self.statements.append(sql)
        if self.fail_sql and self.fail_sql in sql:
            self.fail_sql = None
            raise sqlite3.OperationalError("injected database failure")
        cursor = self.connection.execute(sql, args)
        return [dict(row) for row in cursor.fetchall()] if cursor.description else []

    async def batch(self, statements):
        if self.before_batch:
            callback, self.before_batch = self.before_batch, None
            await callback()
        self.connection.execute("BEGIN")
        try:
            result = [{"results": self.execute(stmt.sql, stmt.args)} for stmt in statements]
            self.connection.execute("COMMIT")
            return result
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise


class FakeProviders:
    """提交与可见性分离；测试必须显式 publish，删除可延后生效。"""
    def __init__(self):
        self.visible = {}
        self.submitted = []
        self.calls = []
        self.fail = {}
        self.hooks = {}
        self.apply_deletes = True

    async def step(self, name):
        self.calls.append(name)
        if name in self.hooks:
            await self.hooks[name]()
        if name in self.fail:
            raise self.fail[name]

    async def embed(self, texts):
        await self.step("embed")
        return [[0.1] for _ in texts]

    async def upsert(self, doc_id, vectors):
        await self.step("upsert")
        self.submitted.append([
            {"id": f"{doc_id}:{index}", "metadata": {"doc_id": doc_id, "chunk_index": index}}
            for index in range(len(vectors))])

    def publish(self, index=-1):
        for vector in self.submitted[index]:
            self.visible[vector["id"]] = copy.deepcopy(vector)

    async def get_vectors(self, ids):
        await self.step("get_vectors")
        return [copy.deepcopy(self.visible[key]) for key in ids if key in self.visible]

    async def delete(self, ids):
        await self.step("delete")
        if self.apply_deletes:
            for key in ids:
                self.visible.pop(key, None)

    async def query(self, vector):
        await self.step("query")
        return [{**copy.deepcopy(item), "score": 0.9} for item in self.visible.values()]


class Harness:
    """服务与替身的组合；auto_background=False 时收集向量任务手动执行。"""
    def __init__(self, settings=None):
        self.db = SQLiteD1()
        self.env = SimpleNamespace(DB=self.db)
        self.repo = Repository(self.env)
        self.providers = FakeProviders()
        self.now = 1_800_000_000
        self.settings = settings or Settings()
        self.service = RagService(self.repo, self.providers, self.settings, clock=lambda: self.now)
        self.auto_background = True
        self.background = []

    async def wait_until(self, coro):
        """ingest/delete 的执行上下文替身：立即执行或收集待手动运行。"""
        if self.auto_background:
            await coro
        else:
            self.background.append(coro)

    async def run_background(self):
        while self.background:
            await self.background.pop(0)

    async def ingest(self, text="本地测试资料"):
        return await self.service.ingest("测试标题", text, self.wait_until)
