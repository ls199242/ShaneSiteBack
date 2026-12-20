"""Agent HTTP 契约测试：真实路由与限流次序，业务服务使用替身。"""
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


class AgentRouteTests(unittest.TestCase):
    """在独立解释器中替换 Worker 桥接，避免影响其他测试的模块缓存。"""

    def run_route_script(self, script):
        bootstrap = textwrap.dedent('''
            import asyncio
            import json
            import secrets
            import sys
            import types
            from types import SimpleNamespace
            from unittest.mock import AsyncMock, Mock, call, patch

            sys.path.insert(0, sys.argv[1])
            workers = types.ModuleType("workers")

            class StubResponse:
                def __init__(self, body="", status=200, headers=None):
                    self.body, self.status, self.headers = body, status, headers or {}

            class StubDurableObject:
                def __init__(self, ctx, env):
                    self.ctx, self.env = ctx, env

            workers.Response = StubResponse
            workers.DurableObject = StubDurableObject
            sys.modules["workers"] = workers
            js = types.ModuleType("js")
            js.JSON = types.SimpleNamespace(stringify=json.dumps)
            sys.modules["js"] = js
            from core.http import HttpError
            from core.router import Ctx, Router
            from modules.agent import routes

            collected = []

            def collect_wait_until(coro):
                collected.append(coro)
                coro.close()
        ''')
        result = subprocess.run(
            [sys.executable, "-I", "-c", bootstrap + textwrap.dedent(script),
             str(Path(__file__).resolve().parents[1] / "src")],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_chat_limits_before_body_then_schedules_run(self):
        """chat 先扣配额再读正文，返回 run_id 并把执行交给 wait_until 后台任务。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                env = types.SimpleNamespace(IP_SALT=secrets.token_urlsafe(32))
                reader = Mock()
                reader.read = AsyncMock(side_effect=[
                    {"done": False, "value": json.dumps(
                        {"question": "查订单", "session_id": "s12345678"}).encode("utf-8")},
                    {"done": True},
                ])
                request = types.SimpleNamespace(
                    headers={"CF-Connecting-IP": "192.0.2.1"},
                    body=Mock(getReader=Mock(return_value=reader)),
                )
                run = SimpleNamespace(run_id="r" * 32, session_id="s12345678")
                service = Mock(spec=["limit", "start_run", "execute_run"])
                service.limit = AsyncMock()
                service.start_run = AsyncMock(return_value=(run, "hash1"))
                service.execute_run = AsyncMock()
                handler, params = router.match("POST", "/api/agent/sup/chat")
                ctx = Ctx(request, env, params, {}, SimpleNamespace(wait_until=collect_wait_until))
                with patch.object(routes, "build_service", return_value=service) as build, \\
                     patch.object(routes, "limited", wraps=routes.limited) as limited, \\
                     patch.object(routes, "read_json", wraps=routes.read_json) as read_json:
                    calls = Mock()
                    calls.attach_mock(limited, "limited")
                    calls.attach_mock(read_json, "read_json")
                    calls.attach_mock(service.start_run, "start_run")
                    calls.attach_mock(service.execute_run, "execute_run")
                    assert await handler(ctx) == {"run_id": "r" * 32, "session_id": "s12345678"}
                    assert calls.mock_calls == [
                        call.limited(ctx, "chat"), call.read_json(ctx),
                        call.start_run("sup", "查订单", "s12345678", "192.0.2.1", env.IP_SALT),
                        call.execute_run(run, "hash1"),
                    ]
                    build.assert_called_once_with(env)
                    assert len(collected) == 1  # execute_run 协程已交给后台
                    reader.releaseLock.assert_called_once_with()

            asyncio.run(verify())
        ''')

    def test_chat_rate_limit_blocks_body_and_business(self):
        """chat 配额耗尽抛 429，不读取请求体，也不创建运行。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                env = types.SimpleNamespace(IP_SALT=secrets.token_urlsafe(32))
                request = types.SimpleNamespace(headers={}, body=Mock())
                service = Mock(spec=["limit", "start_run"])
                service.limit = AsyncMock(side_effect=HttpError(429, "请求次数已达上限"))
                service.start_run = AsyncMock()
                handler, params = router.match("POST", "/api/agent/sup/chat")
                ctx = Ctx(request, env, params, {}, SimpleNamespace(wait_until=collect_wait_until))
                with patch.object(routes, "build_service", return_value=service), \\
                     patch.object(routes, "limited", wraps=routes.limited), \\
                     patch.object(routes, "read_json", new_callable=AsyncMock) as read_json:
                    try:
                        await handler(ctx)
                    except HttpError as exc:
                        assert exc.status == 429
                    else:
                        raise AssertionError("Exhausted chat quota should reject the request")
                    read_json.assert_not_awaited()
                    request.body.getReader.assert_not_called()
                    service.start_run.assert_not_awaited()

            asyncio.run(verify())
        ''')

    def test_events_forwards_to_durable_object_stream(self):
        """events 定位运行的 DO 实例后转发其 SSE 响应，原样返回不建本地流。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                env = types.SimpleNamespace(IP_SALT=secrets.token_urlsafe(32))
                request = types.SimpleNamespace(
                    headers={"CF-Connecting-IP": "192.0.2.1", "Origin": "https://app.example"})
                stub = SimpleNamespace(fetch=AsyncMock(return_value="SSE-RESPONSE"))
                namespace = Mock()
                namespace.getByName = Mock(return_value=stub)
                env.AGENT_RUN = namespace
                service = Mock(spec=["subscribe"])
                service.subscribe = AsyncMock(return_value=("do", "hash1:" + "r" * 32))
                handler, params = router.match("GET", "/api/agent/sup/runs/r" + "1" * 31 + "/events")
                ctx = Ctx(request, env, params, {}, SimpleNamespace(wait_until=collect_wait_until))
                with patch.object(routes, "build_service", return_value=service):
                    assert await handler(ctx) == "SSE-RESPONSE"
                    service.subscribe.assert_awaited_once_with(
                        "sup", "r" + "1" * 31, "192.0.2.1", env.IP_SALT)
                    namespace.getByName.assert_called_once_with("hash1:" + "r" * 32)
                    url = stub.fetch.await_args.args[0]
                    assert url.startswith("https://do/events?origin=")
                    assert "https%3A%2F%2Fapp.example" in url
                    assert len(collected) == 0  # SSE 响应直透，不经 wait_until 后台化

            asyncio.run(verify())
        ''')

    def test_events_missing_binding_returns_503(self):
        """未配置 AGENT_RUN 绑定时订阅返回 503，不触发实例访问。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                env = types.SimpleNamespace(IP_SALT=secrets.token_urlsafe(32))
                request = types.SimpleNamespace(headers={})
                service = Mock(spec=["subscribe"])
                service.subscribe = AsyncMock(return_value=("do", "hash1:" + "r" * 32))
                handler, params = router.match("GET", "/api/agent/sup/runs/r" + "1" * 31 + "/events")
                ctx = Ctx(request, env, params, {}, SimpleNamespace(wait_until=collect_wait_until))
                with patch.object(routes, "build_service", return_value=service):
                    try:
                        await handler(ctx)
                    except HttpError as exc:
                        assert exc.status == 503
                    else:
                        raise AssertionError("Missing AGENT_RUN binding must be rejected")

            asyncio.run(verify())
        ''')

    def test_events_unknown_run_returns_404_without_stream(self):
        """未知或过期运行返回 404，不访问 DO。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                env = types.SimpleNamespace(IP_SALT=secrets.token_urlsafe(32))
                request = types.SimpleNamespace(headers={})
                service = Mock(spec=["subscribe"])
                service.subscribe = AsyncMock(side_effect=HttpError(404, "运行不存在或已过期"))
                handler, params = router.match("GET", "/api/agent/sup/runs/r" + "1" * 31 + "/events")
                ctx = Ctx(request, env, params, {}, SimpleNamespace(wait_until=collect_wait_until))
                with patch.object(routes, "build_service", return_value=service):
                    try:
                        await handler(ctx)
                    except HttpError as exc:
                        assert exc.status == 404
                    else:
                        raise AssertionError("Unknown run must be rejected")

            asyncio.run(verify())
        ''')

    def test_sessions_list_and_detail_are_read_only(self):
        """会话列表与详情直接透传服务结果，不扣配额。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                env = types.SimpleNamespace(IP_SALT=secrets.token_urlsafe(32))
                request = types.SimpleNamespace(headers={"CF-Connecting-IP": "192.0.2.1"})
                sessions = [{"session_id": "s12345678", "title": "标题",
                             "updated_at": "2026-01-01T00:00:00Z", "running": False}]
                detail = {"session_id": "s12345678", "title": "标题", "turns": [], "running": None}
                service = Mock(spec=["list_sessions", "get_session"])
                service.list_sessions = AsyncMock(return_value=sessions)
                service.get_session = AsyncMock(return_value=detail)
                with patch.object(routes, "build_service", return_value=service):
                    handler, params = router.match("GET", "/api/agent/sup/sessions")
                    assert await handler(Ctx(request, env, params, {}, SimpleNamespace(wait_until=collect_wait_until))) == \\
                        {"sessions": sessions}
                    service.list_sessions.assert_awaited_once_with("sup", "192.0.2.1", env.IP_SALT)
                    handler, params = router.match("GET", "/api/agent/sup/sessions/s12345678")
                    assert await handler(Ctx(request, env, params, {}, SimpleNamespace(wait_until=collect_wait_until))) == detail
                    service.get_session.assert_awaited_once_with(
                        "sup", "s12345678", "192.0.2.1", env.IP_SALT)

            asyncio.run(verify())
        ''')


if __name__ == "__main__":
    unittest.main()
