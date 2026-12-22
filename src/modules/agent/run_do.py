"""Agent 运行事件日志的 Durable Object：每运行一个实例，替代原"内存通道 + KV 兜底"。

核心方法（模块级）：run_object_name 拼接 DO 名（user_hash:run_id，不同用户算出
不同名字，天然隔离——命中的实例一定是自己的）；_json_response 出统一 JSON 错误。
EventLog 类（可注入 storage 供离线测试）：append 内存与存储双写并唤醒跟随者
（done/error 置终态）；follow 先回放再实时跟随到终态，QUIET_TIMEOUT 无事件报错
关流；wait_first_event 短暂等待首事件（订阅早于运行开始时容忍，仍空视为不存在）。
SqlEventStorage 适配真实 runtime 的 DO SQLite storage（API 待 wrangler dev 验证）；
InMemory 版在测试内。
AgentRunDO 类：append/get_state 为 RPC（执行方推送、会话详情查询），fetch 的
GET /events 返回 SSE（回放+跟随任务交给 waitUntil/响应流保活），alarm 定期清理
终态实例的存储。
"""
import asyncio
import json
import time
from urllib.parse import parse_qs, urlparse

from workers import DurableObject

from core.http import cors_headers
from ..rag.providers import to_py
from .stream import SseWriter

FIRST_EVENT_WAIT = 5.0
# 单次运行的时间预算上限是 300s（实际默认 60s），超过该静默窗仍未收到终态即可
# 判定执行方已失联（如请求被平台回收），不必让订阅端悬挂十分钟。
QUIET_TIMEOUT = 120.0
CLEANUP_DELAY = 86400.0
POLL_STEP = 0.2


def run_object_name(user_hash, run_id):
    """DO 实例名：user_hash 前缀保证只有本人算出的名字能读到已写入的事件。"""
    return f"{user_hash}:{run_id}"


def _json_response(status, message, env, origin):
    """统一 JSON 错误响应；带 CORS 头，前端 !res.ok 分支可直接读 error。"""
    from workers import Response

    headers = {"Content-Type": "application/json; charset=utf-8"}
    headers.update(cors_headers(env, origin) or {})
    return Response(json.dumps({"error": message}, ensure_ascii=False),
                    status=status, headers=headers)


class EventLog:
    """一次运行的事件日志：追加、回放与跟随；storage 为可注入的追加式存储。"""

    def __init__(self, storage, clock=time.monotonic):
        self.storage, self.clock = storage, clock
        self.events = []
        self.updated = asyncio.Event()
        self.question = ""
        self.created_at = ""
        self.status = "running"
        self.closed = False

    async def append(self, event):
        """追加事件（内存与存储双写）并唤醒跟随者；终态后忽略后续事件。"""
        if self.closed:
            return
        await self.storage.append(event)
        self._absorb(event)
        self.updated.set()

    def _absorb(self, event):
        """把事件并入内存视图并更新派生元数据（题面/终态）。"""
        self.events.append(event)
        kind = event.get("type")
        if kind == "start":
            self.question = event.get("question") or ""
            self.created_at = event.get("created_at") or ""
        elif kind in ("done", "error"):
            self.status = kind
            self.closed = True

    async def replay(self):
        """从 storage 读回全部事件（实例复活后内存为空），以存储为准补齐。"""
        stored = await self.storage.load_all()
        if len(stored) > len(self.events):
            for event in stored[len(self.events):]:
                self._absorb(event)

    def steps(self):
        """从事件流派生步骤列表（已是展示截断版）。"""
        return [{key: event[key] for key in ("tool", "args", "result", "thought")}
                for event in self.events if event.get("type") == "step"]

    async def get_state(self):
        """RPC 返回运行摘要：题面、步骤与当前状态；尚无事件（未开始）返回 None。"""
        await self.replay()
        if not self.events:
            return None
        return {"question": self.question, "steps": self.steps(),
                "status": self.status, "created_at": self.created_at}

    async def wait_first_event(self, timeout=None):
        """等待首个事件出现；超时返回 False（视为运行不存在或早已过期清理）。"""
        if timeout is None:
            timeout = FIRST_EVENT_WAIT
        deadline = self.clock() + timeout
        while True:
            await self.replay()
            if self.events:
                return True
            if self.clock() >= deadline:
                return False
            await asyncio.sleep(POLL_STEP)

    async def follow(self, writer):
        """把事件写入 SSE：先回放已积累部分，再实时跟随到 done/error。

        QUIET_TIMEOUT 内无任何新事件视为执行方失联：把 error 作为终态事件写入
        日志（关闭日志并唤醒所有跟随者），订阅端立即收尾，日志状态也不再停留在
        running；无论何种路径退出都保证关闭写端。
        """
        await self.replay()
        cursor = 0
        try:
            while True:
                while cursor < len(self.events):
                    await writer.send(self.events[cursor])
                    cursor += 1
                    if writer.closed:
                        return
                if self.closed:
                    return
                self.updated.clear()
                try:
                    await asyncio.wait_for(self.updated.wait(), timeout=QUIET_TIMEOUT)
                except asyncio.TimeoutError:
                    await self.append({"type": "error",
                                       "message": "运行状态读取超时，请稍后刷新会话查看结果"})
        finally:
            await writer.close()


class SqlEventStorage:
    """真实 runtime 的 DO SQLite storage 适配（exec/游标 API 以 wrangler dev 实测为准）。"""

    def __init__(self, storage):
        self.storage = storage
        self._ready = False

    def _exec(self, sql, *args):
        if not self._ready:
            self.storage.sql.exec(
                "CREATE TABLE IF NOT EXISTS events "
                "(idx INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL)")
            self._ready = True
        return self.storage.sql.exec(sql, *args)

    async def append(self, event):
        self._exec("INSERT INTO events (payload) VALUES (?)",
                   json.dumps(event, ensure_ascii=False))

    async def load_all(self):
        rows = to_py(self._exec("SELECT payload FROM events ORDER BY idx").toArray()) or []
        events = []
        for row in rows:
            try:
                events.append(json.loads(row["payload"]))
            except (ValueError, KeyError, TypeError):
                continue
        return events

    async def clear(self):
        self._exec("DELETE FROM events")


class AgentRunDO(DurableObject):
    """每个运行一个实例的事件日志 DO；只存事件与派生元数据，不依赖业务模块。"""

    def __init__(self, ctx, env):
        super().__init__(ctx, env)
        self.log = None

    def _log(self):
        """惰性恢复事件日志；同一实例生命周期内复用，复活时从 storage 读回。"""
        if self.log is None:
            self.log = EventLog(SqlEventStorage(self._storage()))
        return self.log

    def _storage(self):
        """DO 存储：SDK 上下文直接暴露 storage，否则回退 state.storage。"""
        storage = getattr(self.ctx, "storage", None)
        if storage is None:
            storage = self.ctx.state.storage
        return storage

    async def append(self, event):
        """RPC：执行方逐事件推送；首次到达终态后调度 24 小时清理 alarm。"""
        log = self._log()
        await log.append(event)
        if log.closed and not getattr(self, "_alarm_set", False):
            self._alarm_set = True
            await self._schedule_cleanup()

    async def get_state(self):
        """RPC：运行摘要（题面/步骤/状态），供会话详情的 running 视图。"""
        return await self._log().get_state()

    async def fetch(self, request):
        """GET /events?origin=… 返回 SSE 流；空日志短暂等待，仍空返回 404。

        跟随任务在后台写流；打开的响应流本身保持 DO 存活，无需 waitUntil。
        跟随结束若日志已达终态（含静默超时写入的 error），顺手调度清理 alarm。
        """
        params = parse_qs(urlparse(str(request.url)).query)
        origin = (params.get("origin") or [""])[0]
        log = self._log()
        if not await log.wait_first_event():
            return _json_response(404, "运行不存在或已过期", self.env, origin)
        writer = SseWriter()
        asyncio.create_task(self._follow_and_cleanup(log, writer))
        return writer.response(cors_headers(self.env, origin))

    async def _follow_and_cleanup(self, log, writer):
        """跟随到终态后调度清理 alarm；异常只记日志，不影响已写出的流。"""
        try:
            await log.follow(writer)
            if log.closed and not getattr(self, "_alarm_set", False):
                self._alarm_set = True
                await self._schedule_cleanup()
        except Exception as exc:
            print("agent run follow error:", f"{type(exc).__name__}: {exc!r}"[:200])

    async def alarm(self):
        """终态 24 小时后清空事件日志，避免 DO 存储无限累积；业务数据已在 D1。"""
        await self._storage().deleteAll()
        self.log = None

    async def _schedule_cleanup(self):
        """终态后安排一次性清理 alarm；setAlarm 不可用时日志随实例一并消亡。"""
        set_alarm = getattr(self._storage(), "setAlarm", None)
        if set_alarm is None:
            return
        try:
            await set_alarm((time.time() + CLEANUP_DELAY) * 1000)
        except Exception as exc:
            print("agent run alarm error:", f"{type(exc).__name__}: {exc!r}"[:200])
