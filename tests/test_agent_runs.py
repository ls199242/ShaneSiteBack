"""Agent 运行通道的离线测试：事件日志 DO（EventLog/SqlEventStorage/AgentRunDO）
与 service 层的运行生命周期（D1 会话 + 事件推送）。"""
import asyncio
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import rag_helpers  # noqa: F401  先行设置 sys.path 并替身 workers 模块
from core.http import HttpError
from modules.agent.config import Settings
from modules.agent.llm import ChatClient
from modules.agent.repository import Repository
from modules.agent.run_do import (CLEANUP_DELAY, AgentRunDO, EventLog, SqlEventStorage,
                                  run_object_name)
from modules.agent.service import AgentService
from modules.agent.sessions import SessionStore, valid_id
from rag_helpers import SQLiteD1
from test_agent_loop import FakeChat, demo_toolbox, tool_chunk


class InMemoryEventStorage:
    """EventLog 的内存存储替身：保序追加；多实例可共享同一存储模拟复活。"""

    def __init__(self):
        self.rows = []

    async def append(self, event):
        self.rows.append(event)

    async def load_all(self):
        return list(self.rows)

    async def clear(self):
        self.rows.clear()


class FakeSqlStorage:
    """DO storage 替身：sql.exec 最小实现（建表/插入/查询/清空）+ setAlarm/deleteAll。"""

    def __init__(self):
        self.rows, self.alarms, self.deleted_all = [], [], False
        self.sql = self

    def exec(self, sql, *args):
        if sql.startswith("CREATE") or sql.startswith("INSERT"):
            if sql.startswith("INSERT"):
                self.rows.append(args[0])
            return None
        if sql.startswith("SELECT"):
            return SimpleNamespace(toArray=lambda: [{"payload": p} for p in self.rows])
        if sql.startswith("DELETE"):
            self.rows.clear()
            return None
        raise AssertionError(f"unexpected sql: {sql}")

    async def setAlarm(self, timestamp_ms):
        self.alarms.append(timestamp_ms)

    async def deleteAll(self):
        self.deleted_all = True
        self.rows.clear()


class RecordingWriter:
    """SSE 写入器替身：记录事件；fail_after 模拟客户端在第 N 个事件后断开。"""

    def __init__(self, fail_after=None):
        self.events, self.closed, self.fail_after, self.cors = [], False, fail_after, None

    async def send(self, event):
        if self.closed:
            return
        if self.fail_after is not None and len(self.events) >= self.fail_after:
            self.closed = True
            return
        self.events.append(event)

    async def close(self):
        self.closed = True

    def response(self, cors=None):
        self.cors = cors
        return "SSE-RESPONSE"


def make_seed():
    """默认事件序列：start + 两条 delta + step。"""
    return [{"type": "start", "question": "查订单", "created_at": "2026-01-01T00:00:00Z"},
            {"type": "delta", "text": "一"},
            {"type": "delta", "text": "二"},
            {"type": "step", "tool": "demo_tool", "args": {}, "result": "结果", "thought": ""}]


async def seed_log(log):
    """把默认事件序列灌入日志。"""
    for event in make_seed():
        await log.append(event)
    return log


class EventLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_append_persists_and_derives_state(self):
        """追加事件双写内存与存储，start/done 派生题面与状态。"""
        log = await seed_log(EventLog(InMemoryEventStorage()))
        self.assertEqual([e["type"] for e in log.events], ["start", "delta", "delta", "step"])
        self.assertEqual(log.question, "查订单")
        self.assertEqual(log.status, "running")
        state = await log.get_state()
        self.assertEqual(state["question"], "查订单")
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["steps"][0]["tool"], "demo_tool")

    async def test_terminal_event_closes_and_ignores_late_events(self):
        """done/error 置终态并关闭，后续追加被忽略（存储也不增长）。"""
        log = await seed_log(EventLog(InMemoryEventStorage()))
        storage = log.storage
        await log.append({"type": "done", "answer": "结论", "steps": []})
        self.assertEqual(log.status, "done")
        await log.append({"type": "delta", "text": "迟到"})
        self.assertEqual([e["type"] for e in log.events][-1], "done")
        self.assertEqual(len(storage.rows), 5)

    async def test_follow_replays_then_streams_until_terminal(self):
        """先回放已积累事件，再实时跟随到 done 并关闭写端。"""
        log = await seed_log(EventLog(InMemoryEventStorage()))
        writer = RecordingWriter()
        task = asyncio.create_task(log.follow(writer))
        await asyncio.sleep(0.01)
        self.assertEqual([e["type"] for e in writer.events], ["start", "delta", "delta", "step"])
        await log.append({"type": "done", "answer": "结论", "steps": []})
        await asyncio.wait_for(task, timeout=1)
        self.assertEqual([e["type"] for e in writer.events],
                         ["start", "delta", "delta", "step", "done"])
        self.assertTrue(writer.closed)

    async def test_client_disconnect_stops_following(self):
        """客户端断开后 follow 放弃剩余事件并返回。"""
        log = await seed_log(EventLog(InMemoryEventStorage()))
        await log.append({"type": "done", "answer": "", "steps": []})
        writer = RecordingWriter(fail_after=2)
        await asyncio.wait_for(log.follow(writer), timeout=1)
        self.assertEqual([e.get("type") for e in writer.events], ["start", "delta"])
        self.assertTrue(writer.closed)

    async def test_follow_reports_error_after_quiet_timeout(self):
        """QUIET_TIMEOUT 内无新事件视为执行方失联：error 写入日志置终态并发给订阅端。"""
        log = await seed_log(EventLog(InMemoryEventStorage()))
        writer = RecordingWriter()
        with patch("modules.agent.run_do.QUIET_TIMEOUT", 0.05):
            await asyncio.wait_for(log.follow(writer), timeout=2)
        self.assertEqual(writer.events[-1]["type"], "error")
        self.assertIn("超时", writer.events[-1]["message"])
        self.assertTrue(writer.closed)
        # error 同时落入日志并关闭：状态不再停留在 running，迟到事件被忽略
        self.assertEqual(log.status, "error")
        self.assertTrue(log.closed)

    async def test_revived_log_replays_from_storage(self):
        """实例复活：新 EventLog 从同一 storage 读回全部事件与派生状态。"""
        log = await seed_log(EventLog(InMemoryEventStorage()))
        await log.append({"type": "done", "answer": "结论", "steps": []})
        revived = EventLog(log.storage)
        state = await revived.get_state()
        self.assertEqual(state["question"], "查订单")
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["steps"][0]["tool"], "demo_tool")
        self.assertTrue(revived.closed)

    async def test_wait_first_event_times_out_on_empty_storage(self):
        """空日志等待超时返回 False；事件出现后立即返回 True。"""
        log = EventLog(InMemoryEventStorage())
        with patch("modules.agent.run_do.POLL_STEP", 0.01):
            self.assertFalse(await log.wait_first_event(timeout=0.05))
            task = asyncio.create_task(log.wait_first_event(timeout=2))
            await asyncio.sleep(0.02)
            await log.append({"type": "start", "question": "问", "created_at": "t"})
            self.assertTrue(await asyncio.wait_for(task, timeout=1))


class SqlEventStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_append_load_and_clear_roundtrip(self):
        """SQL 适配器：追加落行、按序读回、坏 JSON 跳过、清空生效。"""
        fake = FakeSqlStorage()
        storage = SqlEventStorage(fake)
        await storage.append({"type": "delta", "text": "一"})
        await storage.append({"type": "delta", "text": "二"})
        fake.rows.append("坏JSON")  # 直接注入坏行验证容错
        events = await storage.load_all()
        self.assertEqual([e["text"] for e in events], ["一", "二"])
        await storage.clear()
        self.assertEqual(await storage.load_all(), [])


class AgentRunDoTests(unittest.IsolatedAsyncioTestCase):
    SLUG_ENV = SimpleNamespace(ALLOWED_ORIGINS="*")

    def make_do(self):
        storage = FakeSqlStorage()
        do = AgentRunDO(SimpleNamespace(storage=storage), self.SLUG_ENV)
        return do, storage

    async def test_append_and_get_state_via_rpc_surface(self):
        """append RPC 逐事件落日志；get_state 返回题面/步骤/状态。"""
        do, _ = self.make_do()
        await do.append({"type": "start", "question": "查订单", "created_at": "t"})
        await do.append({"type": "step", "tool": "demo_tool", "args": {}, "result": "结果",
                         "thought": ""})
        state = await do.get_state()
        self.assertEqual(state["question"], "查订单")
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["steps"][0]["tool"], "demo_tool")

    async def test_terminal_schedules_cleanup_alarm(self):
        """终态事件后调度一次 24 小时清理 alarm；alarm 触发清空存储。"""
        do, storage = self.make_do()
        before = time.time()
        await do.append({"type": "start", "question": "问", "created_at": "t"})
        await do.append({"type": "done", "answer": "结论", "steps": []})
        self.assertEqual(len(storage.alarms), 1)
        self.assertAlmostEqual(storage.alarms[0] / 1000, before + CLEANUP_DELAY, delta=5)
        await do.append({"type": "delta", "text": "迟到"})  # 终态后不再追加，alarm 不重复调度
        self.assertEqual(len(storage.alarms), 1)
        await do.alarm()
        self.assertTrue(storage.deleted_all)
        self.assertEqual(storage.rows, [])

    async def test_fetch_returns_404_for_empty_log(self):
        """空日志等待首事件超时后返回 404 JSON（带 CORS 与 error 字段）。"""
        do, _ = self.make_do()
        with patch("modules.agent.run_do.POLL_STEP", 0.01):
            resp = await do.fetch(SimpleNamespace(
                url="https://do/events?origin=https%3A%2F%2Fapp.example"))
        self.assertEqual(resp.status, 404)
        self.assertEqual(json.loads(resp.body)["error"], "运行不存在或已过期")
        self.assertEqual(resp.headers["Access-Control-Allow-Origin"], "https://app.example")

    async def test_fetch_streams_sse_via_background_follow(self):
        """有事件时 fetch 立即返回 SSE 响应，跟随任务在后台补发到终态。"""
        do, _ = self.make_do()
        await do.append({"type": "start", "question": "问", "created_at": "t"})
        writer = RecordingWriter()
        with patch("modules.agent.run_do.SseWriter", return_value=writer):
            resp = await do.fetch(SimpleNamespace(url="https://do/events?origin="))
        self.assertEqual(resp, "SSE-RESPONSE")
        self.assertIsNotNone(writer.cors)
        await do.append({"type": "done", "answer": "结论", "steps": []})
        for _ in range(50):
            if writer.closed:
                break
            await asyncio.sleep(0.01)
        self.assertEqual([e["type"] for e in writer.events], ["start", "done"])
        self.assertTrue(writer.closed)


class FakeStub:
    """DO 桩：内部用真实 EventLog + 内存存储，append/get_state 语义与生产一致。"""

    def __init__(self):
        self.log = EventLog(InMemoryEventStorage())

    async def append(self, event):
        await self.log.append(event)

    async def get_state(self):
        return await self.log.get_state()

    @property
    def events(self):
        return self.log.events


class FakeNamespace:
    """DO namespace 替身：getByName 按名建桩，可注入故障。"""

    def __init__(self):
        self.by_name = {}

    def getByName(self, name):
        return self.by_name.setdefault(name, FakeStub())


class BrokenNamespace(FakeNamespace):
    """append 必失败的 namespace：验证推送降级不影响运行落库。"""

    class _BrokenStub(FakeStub):
        async def append(self, event):
            raise RuntimeError("do down")

    def getByName(self, name):
        return self.by_name.setdefault(name, self._BrokenStub())


def make_service(chat, sessions=True, settings=None, run_ns=None):
    """组装待测服务：D1 用真实迁移后的 SQLite，事件通道用可注入 namespace。

    chat 是按轮脚本化的 FakeChat；这里仿照 service 的绑定方式包一层 chat_stream
    契约（与真实 ChatClient 相同的调用形状），回归保护 loop 的可调用契约。
    """
    db = SQLiteD1()
    if run_ns is None:
        run_ns = FakeNamespace()

    class _BoundChat:
        async def chat_stream(self, messages, tools, tool_choice="auto"):
            async for chunk in chat(messages, tool_choice):
                yield chunk

    return AgentService(
        Repository(SimpleNamespace(DB=db)), _BoundChat(), demo_toolbox(), settings or Settings(),
        sessions=SessionStore(SimpleNamespace(DB=db)) if sessions else None,
        run_ns=run_ns,
    ), db, run_ns


class FakeByteStream:
    """JS ReadableStream 替身：getReader 逐块返回预设字节序列。"""

    def __init__(self, *chunks):
        self.chunks = list(chunks)

    def getReader(self):
        return self

    async def read(self):
        if self.chunks:
            return {"done": False, "value": self.chunks.pop(0)}
        return {"done": True}

    def releaseLock(self):
        pass


class ChatClientStreamTests(unittest.IsolatedAsyncioTestCase):
    """ChatClient.chat_stream 离线测试：替身 providers 返回脚本化 SSE 字节流。"""

    def make_client(self, *chunks):
        client = ChatClient(SimpleNamespace(), Settings())
        stub = SimpleNamespace(
            encode=lambda payload: payload, call=AsyncMock(return_value=FakeByteStream(*chunks)))
        client.providers = stub
        return client, stub

    async def test_chat_stream_yields_deltas_then_tool_calls(self):
        """SSE 字节帧跨块缓冲：文本增量逐个产出，工具调用最后整批产出。"""
        frame = (b'data: {"response":"a"}\n\ndata: {"response":"b"}\n\n'
                 b'data: {"tool_calls":[{"index":0,"id":"c1","function":'
                 b'{"name":"query_order","arguments":"{\\"order_id\\":\\"001\\"}"}}]}\n\n')
        client, stub = self.make_client(frame[:40], frame[40:])
        chunks = [chunk async for chunk in client.chat_stream([{"role": "user", "content": "问"}],
                                                              [{"type": "function"}], "auto")]
        self.assertEqual(chunks[:2], [{"content": "a"}, {"content": "b"}])
        self.assertEqual(chunks[2]["tool_calls"],
                         [{"id": "c1", "name": "query_order", "args": {"order_id": "001"}}])
        payload = stub.call.call_args.args[3]
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["tool_choice"], "auto")

    async def test_chat_stream_without_tools_omits_tool_params(self):
        """工具列表为空时不携带 tools/tool_choice 参数。"""
        client, stub = self.make_client(b'data: {"response":"hi"}\n\n')
        chunks = [chunk async for chunk in client.chat_stream([{"role": "user", "content": "问"}], [])]
        self.assertEqual(chunks, [{"content": "hi"}])
        self.assertNotIn("tools", stub.call.call_args.args[3])

    async def test_execute_run_with_real_chat_client_contract(self):
        """回归：service 传给 loop 的 chat 必须是可调用契约，真实 ChatClient 也能跑通。"""
        sse = json.dumps({"response": "结论"}, ensure_ascii=False).encode()
        client, _ = self.make_client(b"data: " + sse + b"\n\n")
        service = AgentService(Repository(SimpleNamespace(DB=SQLiteD1())), client,
                               demo_toolbox(), Settings(), run_ns=FakeNamespace())
        run, user_hash = await service.start_run("sup-agent", "查订单", None, "192.0.2.7", "unit-salt")
        await service.execute_run(run, user_hash)
        done = service.run_ns.by_name[run_object_name(user_hash, run.run_id)].events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["answer"], "结论")


class ServiceRunTests(unittest.IsolatedAsyncioTestCase):
    IP, SALT, SESSION = "192.0.2.7", "unit-salt", "s12345678"

    async def test_start_run_creates_session_with_running_anchor(self):
        """start_run 给会话建行：写 running_run_id 锚点、首题作标题。"""
        service, db, _ = make_service(FakeChat([[{"content": "结论"}]]))
        run, user_hash = await service.start_run("sup-agent", "查订单 001", self.SESSION, self.IP, self.SALT)
        valid_id(run.run_id, "运行 ID")
        row = await service.sessions.session("sup-agent", user_hash, self.SESSION)
        self.assertEqual(row["running_run_id"], run.run_id)
        self.assertEqual(row["title"], "查订单 001")
        self.assertEqual(row["created_at"], row["updated_at"])

    async def test_execute_run_publishes_events_and_appends_turn(self):
        """执行完成：start/delta/step/done 事件推给 DO，D1 落本轮并清 running 锚点。"""
        chat = FakeChat([[{"content": "查一下"}, tool_chunk([{"name": "demo_tool", "args": {"order_id": "001"}}])],
                         [{"content": "结论"}]])
        service, db, run_ns = make_service(chat)
        run, user_hash = await service.start_run("sup-agent", "查订单 001", self.SESSION, self.IP, self.SALT)
        await service.execute_run(run, user_hash)
        stub = run_ns.by_name[run_object_name(user_hash, run.run_id)]
        self.assertEqual([e["type"] for e in stub.events],
                         ["start", "delta", "step", "delta", "done"])
        self.assertEqual(stub.events[-1]["answer"], "结论")
        self.assertEqual(stub.events[-1]["steps"][0]["tool"], "demo_tool")
        turns = await service.sessions.load_turns("sup-agent", user_hash, self.SESSION)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["question"], "查订单 001")
        self.assertEqual(turns[0]["answer"], "结论")
        self.assertEqual(turns[0]["steps"][0]["tool"], "demo_tool")
        self.assertIsNone(await service.sessions.running_run_id("sup-agent", user_hash, self.SESSION))

    async def test_execute_run_prepends_history_from_d1(self):
        """第二轮执行从 D1 读到上一轮的 user/assistant 消息作为上下文（强一致直读）。"""
        chat = FakeChat([[{"content": "结论一"}], [{"content": "结论二"}]])
        service, db, run_ns = make_service(chat)
        run, user_hash = await service.start_run("sup-agent", "第一问", self.SESSION, self.IP, self.SALT)
        await service.execute_run(run, user_hash)
        run, _ = await service.start_run("sup-agent", "第二问", self.SESSION, self.IP, self.SALT)
        await service.execute_run(run, user_hash)
        stub = run_ns.by_name[run_object_name(user_hash, run.run_id)]
        self.assertEqual(stub.events[0]["type"], "start")
        chat_requests = chat.requests
        second_messages = chat_requests[1]["messages"]
        roles = [m["role"] for m in second_messages]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        self.assertEqual(second_messages[1]["content"], "第一问")
        self.assertEqual(second_messages[2]["content"], "结论一")

    async def test_execute_failure_persists_error_and_clears_anchor(self):
        """循环抛 HttpError：error 事件发布、会话清锚点，D1 无本轮记录。"""
        chat = FakeChat([[tool_chunk([{"name": "demo_tool", "args": {}}])]])
        service, db, run_ns = make_service(chat, settings=Settings(max_steps=1))
        run, user_hash = await service.start_run("sup-agent", "查订单", self.SESSION, self.IP, self.SALT)
        await service.execute_run(run, user_hash)
        stub = run_ns.by_name[run_object_name(user_hash, run.run_id)]
        self.assertEqual(stub.events[-1]["type"], "error")
        self.assertIn("上限", stub.events[-1]["message"])
        self.assertIsNone(await service.sessions.running_run_id("sup-agent", user_hash, self.SESSION))
        self.assertEqual(await service.sessions.load_turns("sup-agent", user_hash, self.SESSION), [])

    async def test_execute_crash_reports_generic_error(self):
        """非预期异常：对外只有通用错误文案，细节仅进日志。"""
        chat = FakeChat([[RuntimeError("boom")]])
        service, db, run_ns = make_service(chat)
        run, user_hash = await service.start_run("sup-agent", "查订单", None, self.IP, self.SALT)
        await service.execute_run(run, user_hash)
        stub = run_ns.by_name[run_object_name(user_hash, run.run_id)]
        self.assertEqual(stub.events[-1],
                         {"type": "error", "message": "Agent 处理失败，请稍后再试"})

    async def test_publish_failure_degrades_without_breaking_run(self):
        """DO 不可达：推送静默降级，运行照常完成并落 D1。"""
        chat = FakeChat([[{"content": "结论"}]])
        service, db, run_ns = make_service(chat, run_ns=BrokenNamespace())
        run, user_hash = await service.start_run("sup-agent", "查订单", self.SESSION, self.IP, self.SALT)
        await service.execute_run(run, user_hash)
        turns = await service.sessions.load_turns("sup-agent", user_hash, self.SESSION)
        self.assertEqual(turns[0]["answer"], "结论")
        self.assertIsNone(await service.sessions.running_run_id("sup-agent", user_hash, self.SESSION))

    async def test_subscribe_returns_do_name(self):
        """subscribe 返回 DO 实例名（user_hash:run_id）；非法 ID 400、未知 slug 404。"""
        service, db, run_ns = make_service(FakeChat([[{"content": "结论"}]]))
        run, user_hash = await service.start_run("sup-agent", "查订单", None, self.IP, self.SALT)
        mode, name = await service.subscribe("sup-agent", run.run_id, self.IP, self.SALT)
        self.assertEqual(mode, "do")
        self.assertEqual(name, run_object_name(user_hash, run.run_id))
        with self.assertRaises(HttpError) as caught:
            await service.subscribe("sup-agent", "bad", self.IP, self.SALT)
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(HttpError) as caught:
            await service.subscribe("nope", run.run_id, self.IP, self.SALT)
        self.assertEqual(caught.exception.status, 404)

    async def test_get_session_includes_running_view_then_none(self):
        """会话详情：执行中返回题面与步骤（来自 DO get_state），完成后 running 为 None。"""
        service, db, run_ns = make_service(FakeChat([[{"content": "结论"}]]))
        run, user_hash = await service.start_run("sup-agent", "查订单 001", self.SESSION,
                                                 self.IP, self.SALT)
        detail = await service.get_session("sup-agent", self.SESSION, self.IP, self.SALT)
        self.assertEqual(detail["running"]["run_id"], run.run_id)
        self.assertEqual(detail["running"]["question"], "查订单 001")
        await service.execute_run(run, user_hash)
        detail = await service.get_session("sup-agent", self.SESSION, self.IP, self.SALT)
        self.assertIsNone(detail["running"])
        self.assertEqual(len(detail["turns"]), 1)

    async def test_validation_matrix(self):
        """slug 未知 404、问题非法 400、会话 ID 非法 400、缺 salt 503。"""
        service, db, run_ns = make_service(FakeChat([]))
        with self.assertRaises(HttpError) as caught:
            await service.start_run("nope", "问题", None, self.IP, self.SALT)
        self.assertEqual(caught.exception.status, 404)
        for bad_question in ("", None, "x" * 1001):
            with self.assertRaises(HttpError) as caught:
                await service.start_run("sup-agent", bad_question, None, self.IP, self.SALT)
            self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(HttpError) as caught:
            await service.start_run("sup-agent", "问题", "bad", self.IP, self.SALT)
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(HttpError) as caught:
            await service.start_run("sup-agent", "问题", None, self.IP, "")
        self.assertEqual(caught.exception.status, 503)

    async def test_sessions_disabled_returns_empty_and_404(self):
        """未配置存储：会话列表为空、详情 404、带 session_id 的运行 503。"""
        service, db, run_ns = make_service(FakeChat([[{"content": "结论"}]]), sessions=False)
        self.assertEqual(await service.list_sessions("sup-agent", self.IP, self.SALT), [])
        with self.assertRaises(HttpError) as caught:
            await service.get_session("sup-agent", self.SESSION, self.IP, self.SALT)
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(HttpError) as caught:
            await service.start_run("sup-agent", "问题", self.SESSION, self.IP, self.SALT)
        self.assertEqual(caught.exception.status, 503)

    async def test_running_view_silently_ignores_do_failure(self):
        """DO get_state 失败时 running 视图降级为 None，详情其余字段正常。"""
        chat = FakeChat([[{"content": "结论"}]])
        service, db, run_ns = make_service(chat)

        class ExplodingStub(FakeStub):
            async def get_state(self):
                raise RuntimeError("do gone")

        run, user_hash = await service.start_run("sup-agent", "查订单", self.SESSION, self.IP, self.SALT)
        run_ns.by_name[run_object_name(user_hash, run.run_id)] = ExplodingStub()
        detail = await service.get_session("sup-agent", self.SESSION, self.IP, self.SALT)
        self.assertIsNone(detail["running"])
        self.assertEqual(detail["session_id"], self.SESSION)
        self.assertIsNotNone(await service.sessions.running_run_id(
            "sup-agent", user_hash, self.SESSION))  # DO 不可达不动锚点

    async def test_running_view_releases_terminal_zombie_anchor(self):
        """执行方已死在终态前：DO 显示 done 但锚点未清，读取详情时自愈释放。"""
        service, db, run_ns = make_service(FakeChat([[{"content": "结论"}]]))
        run, user_hash = await service.start_run("sup-agent", "查订单", self.SESSION,
                                                 self.IP, self.SALT)
        stub = run_ns.by_name[run_object_name(user_hash, run.run_id)]
        await stub.append({"type": "done", "answer": "", "steps": []})  # 模拟锚点残留
        detail = await service.get_session("sup-agent", self.SESSION, self.IP, self.SALT)
        self.assertIsNone(detail["running"])
        self.assertIsNone(await service.sessions.running_run_id(
            "sup-agent", user_hash, self.SESSION))

    async def test_running_view_heals_stale_running_zombie(self):
        """运行远超时间预算仍无终态：读取详情时补 error 终态并释放锚点。"""
        service, db, run_ns = make_service(FakeChat([[{"content": "结论"}]]))
        run, user_hash = await service.start_run("sup-agent", "查订单", self.SESSION,
                                                 self.IP, self.SALT)
        stub = run_ns.by_name[run_object_name(user_hash, run.run_id)]
        stub.log.created_at = "2020-01-01T00:00:00Z"  # 直接把题面时刻推至远古
        detail = await service.get_session("sup-agent", self.SESSION, self.IP, self.SALT)
        self.assertIsNone(detail["running"])
        self.assertIsNone(await service.sessions.running_run_id(
            "sup-agent", user_hash, self.SESSION))
        self.assertEqual(stub.events[-1]["type"], "error")
        self.assertEqual(stub.log.status, "error")

    async def test_get_session_404_for_expired_session(self):
        """超过保留期的会话详情返回 404（文案与不存在一致）。"""
        from datetime import datetime, timedelta, timezone
        service, db, run_ns = make_service(FakeChat([[{"content": "结论"}]]))
        run, user_hash = await service.start_run("sup-agent", "查订单", self.SESSION,
                                                 self.IP, self.SALT)
        await service.execute_run(run, user_hash)
        stale = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(
            timespec="seconds").replace("+00:00", "Z")
        db.connection.execute(
            "UPDATE agent_sessions SET updated_at = ? WHERE session_id = ?", (stale, self.SESSION))
        with self.assertRaises(HttpError) as caught:
            await service.get_session("sup-agent", self.SESSION, self.IP, self.SALT)
        self.assertEqual(caught.exception.status, 404)


if __name__ == "__main__":
    unittest.main()
