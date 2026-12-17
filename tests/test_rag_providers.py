"""真实 Providers 适配器的本地绑定测试：读取形状错误、超时与受理语义。"""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
import unittest
import uuid

from rag_helpers import Harness
from core.http import HttpError
from modules.rag.config import EMBEDDING_DIMENSIONS, Settings
from modules.rag.providers import Providers


class Binding:
    def __init__(self):
        self.received = []
        self.read_result = []
        self.read_error = None
        self.block = False

    async def run(self, model, payload):
        return {"data": [[0.0] * EMBEDDING_DIMENSIONS for _ in payload["text"]]}

    async def upsert(self, vectors):
        self.received.extend(vectors)
        return {"mutationId": str(uuid.uuid4())}

    async def deleteByIds(self, ids):
        self.read_result = []
        return {"mutationId": str(uuid.uuid4())}

    async def getByIds(self, ids):
        if self.block:
            await asyncio.Event().wait()
        if self.read_error:
            raise self.read_error
        return self.read_result


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_upsert_submits_deterministic_ids_without_version_tracking(self):
        """upsert 只提交 doc_id/chunk_index metadata，受理即可，无凭据校验。"""
        binding = Binding()
        providers = Providers(SimpleNamespace(RAG_INDEX=binding), Settings(), encode=lambda x: x, decode=lambda x: x)
        doc_id = str(uuid.uuid4())
        await providers.upsert(doc_id, [[0.1], [0.2]])
        self.assertEqual(binding.received, [
            {"id": f"{doc_id}:0", "values": [0.1], "metadata": {"doc_id": doc_id, "chunk_index": 0}},
            {"id": f"{doc_id}:1", "values": [0.2], "metadata": {"doc_id": doc_id, "chunk_index": 1}},
        ])
        await providers.delete([f"{doc_id}:0", f"{doc_id}:1"])

    async def test_read_shape_errors_and_upstream_failure_are_not_empty(self):
        binding = Binding()
        providers = Providers(SimpleNamespace(RAG_INDEX=binding), Settings(), encode=lambda x: x, decode=lambda x: x)
        doc_id = str(uuid.uuid4())
        ids = [f"{doc_id}:0"]
        for result in (None, {}, [None], [{"id": "unexpected"}], [{"id": ids[0]}, {"id": ids[0]}]):
            binding.read_result = result
            with self.assertRaises(HttpError):
                await providers.get_vectors(ids)
        binding.read_error = RuntimeError("upstream unavailable")
        with self.assertRaises(HttpError) as raised:
            await providers.get_vectors(ids)
        self.assertEqual(raised.exception.status, 502)

    async def test_single_provider_timeout(self):
        binding = Binding()
        binding.block = True
        providers = Providers(SimpleNamespace(RAG_INDEX=binding), replace(Settings(), provider_timeout=0.01),
            encode=lambda x: x, decode=lambda x: x)
        with self.assertRaises(HttpError) as raised:
            await providers.get_vectors([str(uuid.uuid4())])
        self.assertEqual(raised.exception.status, 504)

    async def test_generate_uses_independent_timeout_budget(self):
        """LLM 生成走 generate_timeout；推理默认关闭，避免预算被思考耗尽。"""
        seen = {}

        class SlowRun:
            def __init__(self, delay):
                self.delay = delay

            async def run(self, model, payload):
                seen.update(payload)
                await asyncio.sleep(self.delay)
                return {"response": "生成完成的回答"}

        providers = Providers(SimpleNamespace(AI=SlowRun(0.05)),
            replace(Settings(), provider_timeout=0.01, generate_timeout=1),
            encode=lambda x: x, decode=lambda x: x)
        answer = await providers.generate([{"role": "user", "content": "提问"}])
        self.assertEqual(answer, "生成完成的回答")
        self.assertEqual(seen.get("chat_template_kwargs"), {"enable_thinking": False})

    async def test_empty_read_is_valid_observation(self):
        """getByIds 返回空列表是合法观测，不抛错；删除确认与写入未完成判定都依赖它。"""
        binding = Binding()
        providers = Providers(SimpleNamespace(RAG_INDEX=binding), Settings(), encode=lambda x: x, decode=lambda x: x)
        self.assertEqual(await providers.get_vectors([f"{str(uuid.uuid4())}:0"]), [])

    async def test_id_operations_are_batched_by_twenty(self):
        """getByIds/deleteByIds 单次最多 20 个 id（超限 code 40007），自动分批并合并结果。"""
        calls = []

        class LimitedBinding:
            async def getByIds(self, ids):
                calls.append(("getByIds", len(ids)))
                if len(ids) > 20:
                    raise RuntimeError("VECTOR_GET_ERROR (code = 40007): too many ids")
                return [{"id": value, "metadata": {"doc_id": "d", "chunk_index": 0}} for value in ids]

            async def deleteByIds(self, ids):
                calls.append(("deleteByIds", len(ids)))
                if len(ids) > 20:
                    raise RuntimeError("too many ids")
                return {}

        providers = Providers(SimpleNamespace(RAG_INDEX=LimitedBinding()), Settings(),
            encode=lambda x: x, decode=lambda x: x)
        doc_id = str(uuid.uuid4())
        ids = [f"{doc_id}:{index}" for index in range(30)]
        vectors = await providers.get_vectors(ids)
        self.assertEqual(len(vectors), 30)
        self.assertEqual(calls, [("getByIds", 20), ("getByIds", 10)])
        await providers.delete(ids)
        self.assertEqual(calls[2:], [("deleteByIds", 20), ("deleteByIds", 10)])

    async def test_invalid_read_never_finishes_deletion(self):
        for invalid in (None, {}, [None], [{"id": "unexpected"}]):
            h = Harness()
            result = await h.ingest()
            await h.repo.begin_delete(result["id"], h.now)
            binding = Binding()
            binding.read_result = invalid
            h.env.RAG_INDEX = binding
            h.service.providers = Providers(h.env, h.settings, encode=lambda x: x, decode=lambda x: x)
            with self.assertRaises(HttpError):
                await h.service.sync(result["id"])
            self.assertEqual((await h.repo.get(result["id"]))["status"], "deleting")
