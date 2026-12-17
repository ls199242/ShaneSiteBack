"""公开只读与管理 HTTP 契约测试：真实路由及鉴权，业务服务使用异步替身。"""
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


class RagRouteTests(unittest.TestCase):
    """在独立解释器中替换 Worker 桥接，避免影响其他测试的模块缓存。"""

    def run_route_script(self, script):
        bootstrap = textwrap.dedent('''
            import asyncio
            import copy
            import json
            import secrets
            import sys
            import types
            import uuid
            from unittest.mock import AsyncMock, Mock, call, patch

            sys.path.insert(0, sys.argv[1])
            workers = types.ModuleType("workers")
            workers.Response = object
            sys.modules["workers"] = workers
            js = types.ModuleType("js")
            js.JSON = types.SimpleNamespace(stringify=json.dumps)
            sys.modules["js"] = js
            from core.http import HttpError
            from core.router import Ctx, Router
            from modules.rag import routes
        ''')
        result = subprocess.run(
            [sys.executable, "-I", "-c", bootstrap + textwrap.dedent(script),
             str(Path(__file__).resolve().parents[1] / "src")],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_public_document_list_and_detail_filter_fields(self):
        """无管理配置也可读列表/切片，只公开白名单字段，不改动管理响应或推进写操作。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                doc_id = str(uuid.uuid4())
                summary = {
                    "id": doc_id, "title": "公开文档", "char_count": 8, "chunk_count": 2,
                    "status": "ingesting", "created_at": "2026-12-16T00:00:00Z",
                    "updated_at": "2026-12-16T00:01:00Z",
                }
                document = {
                    **summary, "error": "向量写入未完成",
                    "last_synced_at": None, "status_changed_at": "2026-12-16T00:01:00Z",
                    "future_admin_field": "仅管理可见",
                }
                listing = {
                    "docs": [document], "used_chunks": 2, "max_chunks": 2000,
                    "future_admin_field": "仅管理可见",
                }
                detail = {**document, "chunks": ["第一片段", "第二片段"]}
                original_listing, original_detail = copy.deepcopy((listing, detail))
                service = Mock(spec=["list_docs", "get_doc"])
                service.list_docs = AsyncMock(return_value=listing)
                service.get_doc = AsyncMock(return_value=detail)
                public_env = types.SimpleNamespace()
                public_request = types.SimpleNamespace(headers={})
                with patch.object(routes, "build_service", return_value=service):
                    handler, params = router.match("GET", "/api/rag/docs")
                    result = await handler(Ctx(public_request, public_env, params, {}))
                    assert result == {"docs": [summary], "used_chunks": 2, "max_chunks": 2000}
                    handler, params = router.match("GET", f"/api/rag/docs/{doc_id}")
                    result = await handler(Ctx(public_request, public_env, params, {}))
                    assert result == {**summary, "chunks": detail["chunks"]}
                    assert service.mock_calls == [call.list_docs(), call.get_doc(doc_id)]
                    assert listing == original_listing and detail == original_detail

                    credential = secrets.token_urlsafe(32)
                    admin_env = types.SimpleNamespace(ADMIN_TOKEN=credential)
                    admin_request = types.SimpleNamespace(headers={"Authorization": f"Bearer {credential}"})
                    handler, params = router.match("GET", "/api/rag/admin/docs")
                    assert await handler(Ctx(admin_request, admin_env, params, {})) == original_listing
                    handler, params = router.match("GET", f"/api/rag/admin/docs/{doc_id}")
                    assert await handler(Ctx(admin_request, admin_env, params, {})) == original_detail
                    assert service.mock_calls == [
                        call.list_docs(), call.get_doc(doc_id), call.list_docs(), call.get_doc(doc_id),
                    ]

            asyncio.run(verify())
        ''')

    def test_public_search_limits_before_reading_and_searching(self):
        """无 token 的试检索复用 search 配额，限流成功后才读取 JSON 和调用检索。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                env = types.SimpleNamespace(IP_SALT=secrets.token_urlsafe(32))
                query = "检索文档"
                reader = Mock()
                reader.read = AsyncMock(side_effect=[
                    {"done": False, "value": json.dumps({"query": query}).encode("utf-8")},
                    {"done": True},
                ])
                request = types.SimpleNamespace(
                    headers={"CF-Connecting-IP": "192.0.2.1"},
                    body=Mock(getReader=Mock(return_value=reader)),
                )
                matches = [{
                    "doc_id": str(uuid.uuid4()), "chunk_index": 0,
                    "title": "公开文档", "score": 0.9, "text": "第一片段",
                }]
                service = Mock(spec=["limit", "search"])
                service.limit = AsyncMock()
                service.search = AsyncMock(return_value=matches)
                handler, params = router.match("POST", "/api/rag/search")
                ctx = Ctx(request, env, params, {})
                with patch.object(routes, "build_service", return_value=service) as build, \\
                     patch.object(routes, "limited", wraps=routes.limited) as limited, \\
                     patch.object(routes, "read_json", wraps=routes.read_json) as read_json:
                    calls = Mock()
                    calls.attach_mock(limited, "limited")
                    calls.attach_mock(read_json, "read_json")
                    calls.attach_mock(service.search, "search")
                    assert await handler(ctx) == {"matches": matches}
                    assert calls.mock_calls == [
                        call.limited(ctx, "search"), call.read_json(ctx), call.search(query),
                    ]
                    limited.assert_awaited_once_with(ctx, "search")
                    read_json.assert_awaited_once_with(ctx)
                    service.limit.assert_awaited_once_with("search", "192.0.2.1", env.IP_SALT)
                    service.search.assert_awaited_once_with(query)
                    build.assert_called_once_with(env)
                    reader.releaseLock.assert_called_once_with()

            asyncio.run(verify())
        ''')

    def test_public_search_rate_limit_blocks_body_and_business(self):
        """search 配额耗尽抛 429，不读取请求体，也不调用检索业务。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                env = types.SimpleNamespace(IP_SALT=secrets.token_urlsafe(32))
                request = types.SimpleNamespace(headers={}, body=Mock())
                service = Mock(spec=["limit", "search"])
                service.limit = AsyncMock(side_effect=HttpError(429, "检索请求过于频繁"))
                service.search = AsyncMock()
                handler, params = router.match("POST", "/api/rag/search")
                ctx = Ctx(request, env, params, {})
                with patch.object(routes, "build_service", return_value=service) as build, \\
                     patch.object(routes, "limited", wraps=routes.limited) as limited, \\
                     patch.object(routes, "read_json", new_callable=AsyncMock) as read_json:
                    try:
                        await handler(ctx)
                    except HttpError as exc:
                        assert exc.status == 429
                    else:
                        raise AssertionError("Exhausted search quota should reject the request")
                    limited.assert_awaited_once_with(ctx, "search")
                    service.limit.assert_awaited_once_with("search", "unknown", env.IP_SALT)
                    build.assert_called_once_with(env)
                    read_json.assert_not_awaited()
                    request.body.getReader.assert_not_called()
                    service.search.assert_not_awaited()

            asyncio.run(verify())
        ''')

    def test_all_admin_writes_reject_missing_and_wrong_tokens_before_business(self):
        """导入、同步、删除都先鉴权，拒绝后不读取正文或进入业务。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                credential = secrets.token_urlsafe(32)
                wrong_credential = secrets.token_urlsafe(32)
                assert wrong_credential != credential
                env = types.SimpleNamespace(ADMIN_TOKEN=credential)
                doc_id = str(uuid.uuid4())
                endpoints = [
                    ("POST", "/api/rag/admin/docs", {}),
                    ("POST", "/api/rag/admin/search", {}),
                    ("POST", f"/api/rag/admin/docs/{doc_id}/sync", {}),
                    ("DELETE", f"/api/rag/admin/docs/{doc_id}", {}),
                ]
                service = Mock()
                with patch.object(routes, "build_service", return_value=service) as build, \\
                     patch.object(routes, "limited", new_callable=AsyncMock) as limited, \\
                     patch.object(routes, "read_json", new_callable=AsyncMock) as read_json:
                    for headers in ({}, {"Authorization": f"Bearer {wrong_credential}"}):
                        for method, path, query in endpoints:
                            handler, params = router.match(method, path)
                            request = types.SimpleNamespace(headers=headers, body=Mock())
                            try:
                                await handler(Ctx(request, env, params, query))
                            except HttpError as exc:
                                assert exc.status == 401, (method, path, exc.status)
                            else:
                                raise AssertionError(f"{method} {path} omitted admin authentication")
                            build.assert_not_called()
                            limited.assert_not_awaited()
                            read_json.assert_not_awaited()
                            request.body.getReader.assert_not_called()
                            assert service.mock_calls == []

            asyncio.run(verify())
        ''')

    def test_admin_actions_pass_wait_until_and_import_is_always_202(self):
        """导入固定 202；同步/删除把执行上下文的 wait_until 交给服务层。"""
        self.run_route_script('''
            async def verify():
                router = Router()
                routes.register(router)
                credential = secrets.token_urlsafe(32)
                env = types.SimpleNamespace(ADMIN_TOKEN=credential)
                doc_id = str(uuid.uuid4())
                service = Mock()
                service.list_docs = AsyncMock(return_value={"docs": [], "used_chunks": 0, "max_chunks": 2000})
                service.get_doc = AsyncMock(return_value={"id": doc_id, "status": "ingesting"})
                service.ingest = AsyncMock(
                    return_value={"ok": True, "id": doc_id, "chunks": 2, "status": "ingesting"})
                service.sync = AsyncMock(return_value={"ok": True, "id": doc_id, "status": "ingesting"})
                service.delete = AsyncMock(return_value={"ok": True, "id": doc_id, "status": "deleting"})
                request = types.SimpleNamespace(headers={"Authorization": f"Bearer {credential}"})

                async def wait_until(coro):
                    coro.close()

                ctx = Ctx(request, env, {}, {}, wait_until)
                with patch.object(routes, "build_service", return_value=service):
                    handler, params = router.match("GET", "/api/rag/admin/docs")
                    await handler(Ctx(request, env, params, {}, wait_until))
                    handler, params = router.match("GET", f"/api/rag/admin/docs/{doc_id}")
                    await handler(Ctx(request, env, params, {}, wait_until))
                    service.sync.assert_not_awaited()
                    service.delete.assert_not_awaited()

                    handler, params = router.match("POST", f"/api/rag/admin/docs/{doc_id}/sync")
                    result = await handler(Ctx(request, env, params, {}, wait_until))
                    assert result["status"] == "ingesting"
                    service.sync.assert_awaited_once_with(doc_id)

                    handler, params = router.match("DELETE", f"/api/rag/admin/docs/{doc_id}")
                    delete_ctx = Ctx(request, env, params, {}, wait_until)
                    result = await handler(delete_ctx)
                    assert result[1] == 202
                    assert result[0]["status"] == "deleting"
                    service.delete.assert_awaited_once_with(doc_id, delete_ctx.wait_until)

                    # 导入读取正文并传入 wait_until，固定 202
                    reader = Mock()
                    reader.read = AsyncMock(side_effect=[
                        {"done": False, "value": json.dumps(
                            {"title": "标题", "text": "正文"}).encode("utf-8")},
                        {"done": True},
                    ])
                    import_request = types.SimpleNamespace(
                        headers={"Authorization": f"Bearer {credential}"},
                        body=Mock(getReader=Mock(return_value=reader)),
                    )
                    import_ctx = Ctx(import_request, env, {}, {}, wait_until)
                    handler, params = router.match("POST", "/api/rag/admin/docs")
                    result = await handler(import_ctx)
                    assert result[1] == 202
                    assert result[0]["status"] == "ingesting"
                    service.ingest.assert_awaited_once_with("标题", "正文", import_ctx.wait_until)
                    reader.releaseLock.assert_called_once_with()

            asyncio.run(verify())
        ''')

    def test_body_timeout_cancel_and_validation_keep_reader_cleanup(self):
        self.run_route_script('''
            async def verify():
                reader = Mock()
                reader.cancel = AsyncMock()
                reader.read = AsyncMock()
                request = types.SimpleNamespace(headers={}, body=Mock(getReader=Mock(return_value=reader)))
                ctx = Ctx(request, types.SimpleNamespace(), {}, {})
                async def timeout(coro, timeout):
                    coro.close()
                    raise asyncio.TimeoutError()
                with patch.object(routes.asyncio, "wait_for", side_effect=timeout):
                    try:
                        await routes.read_json(ctx)
                    except HttpError as exc:
                        assert exc.status == 408
                    else:
                        raise AssertionError("Body timeout must fail")
                reader.cancel.assert_awaited_once()
                reader.releaseLock.assert_called_once()
                for payload, status in ((b"[]", 400), (b"invalid", 400),
                                        (b"x" * (routes.MAX_BODY_BYTES + 1), 413)):
                    reader.reset_mock()
                    reader.read = AsyncMock(side_effect=[{"done": False, "value": payload}, {"done": True}])
                    try:
                        await routes.read_json(ctx)
                    except HttpError as exc:
                        assert exc.status == status
                    else:
                        raise AssertionError("Malformed body must fail")
                    reader.releaseLock.assert_called_once()
                    if status == 413:
                        reader.cancel.assert_awaited_once()
                for declared, status in (("-1", 400), ("bad", 400), (str(routes.MAX_BODY_BYTES + 1), 413)):
                    request.headers = {"Content-Length": declared}
                    reader.reset_mock()
                    try:
                        await routes.read_json(ctx)
                    except HttpError as exc:
                        assert exc.status == status
                    else:
                        raise AssertionError("Bad declared length must fail")
                    reader.read.assert_not_awaited()
            asyncio.run(verify())
        ''')
