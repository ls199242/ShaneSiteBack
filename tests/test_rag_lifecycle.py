"""真实 SQLite 验证入库/删除状态机：D1 先行、异步向量任务、手动同步确认与 10 分钟兜底。"""
import secrets
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from rag_helpers import Harness
from core.http import HttpError
from modules.rag.config import STALE_SECONDS, Settings, load_settings


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = Harness()

    async def test_d1_precedes_vectors_and_background_task_confirms_indexed(self):
        """D1 落库成功即受理 ingesting；后台任务完成后标记 indexed。"""
        async def check_reserved():
            rows = await self.h.repo.list()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "ingesting")
            self.assertIsNone(rows[0]["last_synced_at"])
        self.h.providers.hooks["embed"] = check_reserved
        result = await self.h.ingest()
        self.assertEqual(result["status"], "ingesting")
        self.assertEqual(result["chunks"], 1)
        doc = await self.h.repo.get(result["id"])
        self.assertEqual(doc["status"], "indexed")
        self.assertIsNotNone(doc["last_synced_at"])
        self.assertEqual(self.h.providers.calls, ["embed", "upsert"])

    async def test_d1_failure_errors_directly_and_never_touches_vectors(self):
        """D1 写入失败直接报错，不提交任何向量操作，也不残留记录。"""
        self.h.db.fail_sql = "INSERT INTO rag_documents"
        with self.assertRaises(HttpError) as raised:
            await self.h.ingest()
        self.assertEqual(raised.exception.status, 500)
        self.assertEqual(await self.h.repo.list(), [])
        self.assertEqual(self.h.providers.calls, [])

    async def test_chunk_limit_rejects_before_reserving_or_embedding(self):
        text = ("# 章节\n" + "文" * 260 + "\n") * 33
        self.assertLessEqual(len(text), 10_000)
        with self.assertRaises(HttpError) as raised:
            await self.h.ingest(text)
        self.assertEqual(raised.exception.status, 413)
        self.assertIn("32", raised.exception.message)
        self.assertEqual(await self.h.repo.list(), [])
        self.assertEqual(self.h.providers.calls, [])

    async def test_sync_requires_all_ids_and_exact_metadata(self):
        """同步只在全部切片可见且 metadata 指向本文档时确认 indexed。

        后台任务被杀时向量可能已提交可见但 D1 仍是 ingesting，此处直接操作替身模拟该状态。
        """
        self.h.auto_background = False
        result = await self.h.ingest("文" * 900)
        self.assertEqual((await self.h.repo.get(result["id"]))["status"], "ingesting")
        chunks = (await self.h.repo.get(result["id"]))["chunks"]
        await self.h.providers.upsert(result["id"], await self.h.providers.embed(chunks))
        self.h.providers.publish()
        original = {key: dict(value) for key, value in self.h.providers.visible.items()}
        self.h.providers.visible.pop(f"{result['id']}:1")
        self.assertEqual((await self.h.service.sync(result["id"]))["status"], "ingesting")
        self.h.providers.visible = original
        vector = self.h.providers.visible[f"{result['id']}:0"]
        for key, wrong in (("doc_id", str(uuid.uuid4())), ("chunk_index", 1), ("chunk_index", True)):
            value = vector["metadata"][key]
            vector["metadata"][key] = wrong
            self.assertEqual((await self.h.service.sync(result["id"]))["status"], "ingesting")
            vector["metadata"][key] = value
        self.assertEqual((await self.h.service.sync(result["id"]))["status"], "indexed")

    async def test_index_task_failure_keeps_ingesting_with_error_until_stale(self):
        """后台写入失败仅记录 error；状态保持 ingesting，超时后 stale 供人工兜底。"""
        self.h.auto_background = False
        self.h.providers.fail["embed"] = RuntimeError("upstream down")
        result = await self.h.ingest()
        self.assertEqual((await self.h.repo.get(result["id"]))["status"], "ingesting")
        await self.h.run_background()
        doc = await self.h.repo.get(result["id"])
        self.assertEqual(doc["status"], "ingesting")
        self.assertIn("向量写入未完成", doc["error"])
        self.assertFalse((await self.h.service.sync(result["id"]))["stale"])
        self.h.now += STALE_SECONDS + 10
        response = await self.h.service.sync(result["id"])
        self.assertEqual(response["status"], "ingesting")
        self.assertTrue(response["stale"])
        # 兜底删除可以清理半成品
        await self.h.service.delete(result["id"], self.h.wait_until)
        self.assertEqual((await self.h.service.sync(result["id"]))["status"], "deleted")
        self.assertIsNone(await self.h.repo.get(result["id"]))

    async def test_delete_confirms_by_empty_vectors_and_removes_row(self):
        """删除先置 deleting，同步确认远端为空后物理移除记录。"""
        result = await self.h.ingest()
        self.h.providers.publish()
        self.assertEqual((await self.h.service.delete(result["id"], self.h.wait_until))["status"], "deleting")
        doc = await self.h.repo.get(result["id"])
        self.assertEqual(doc["status"], "deleting")
        self.assertIsNone(doc["error"])
        response = await self.h.service.sync(result["id"])
        self.assertEqual(response["status"], "deleted")
        self.assertIsNone(await self.h.repo.get(result["id"]))
        # 已删除记录的同步返回 404
        with self.assertRaises(HttpError) as raised:
            await self.h.service.sync(result["id"])
        self.assertEqual(raised.exception.status, 404)

    async def test_residual_vectors_stay_deleting_until_retry_delete(self):
        """远端仍有向量时保持 deleting；超时后 stale，重试删除重新提交并最终移除。"""
        self.h.providers.apply_deletes = False
        result = await self.h.ingest()
        self.h.providers.publish()
        await self.h.service.delete(result["id"], self.h.wait_until)
        response = await self.h.service.sync(result["id"])
        self.assertEqual(response["status"], "deleting")
        self.assertFalse(response["stale"])
        self.assertIn("向量尚未删除", response["error"])
        self.h.now += STALE_SECONDS + 10
        response = await self.h.service.sync(result["id"])
        self.assertTrue(response["stale"])
        # 重试删除 = 再次调用 delete，重置计时并重新提交
        self.h.providers.apply_deletes = True
        await self.h.service.delete(result["id"], self.h.wait_until)
        response = await self.h.service.sync(result["id"])
        self.assertEqual(response["status"], "deleted")
        self.assertEqual(self.h.providers.calls.count("delete"), 2)

    async def test_delete_task_failure_records_error_and_retry_succeeds(self):
        """删除提交失败不改变状态，记录 error；重试后可同步确认。"""
        self.h.auto_background = False
        result = await self.h.ingest()
        self.h.providers.fail["delete"] = RuntimeError("vector down")
        await self.h.service.delete(result["id"], self.h.wait_until)
        await self.h.run_background()
        doc = await self.h.repo.get(result["id"])
        self.assertEqual(doc["status"], "deleting")
        self.assertIn("向量尚未删除", doc["error"])
        self.h.providers.fail.clear()
        await self.h.service.delete(result["id"], self.h.wait_until)
        await self.h.run_background()
        self.assertEqual((await self.h.service.sync(result["id"]))["status"], "deleted")

    async def test_sync_on_indexed_returns_without_touching_vectors(self):
        result = await self.h.ingest()
        before = list(self.h.providers.calls)
        response = await self.h.service.sync(result["id"])
        self.assertEqual(response["status"], "indexed")
        self.assertFalse(response["stale"])
        self.assertEqual(self.h.providers.calls, before)
        self.assertEqual(self.h.providers.calls.count("get_vectors"), 0)

    async def test_delete_missing_doc_raises_404(self):
        with self.assertRaises(HttpError) as raised:
            await self.h.service.delete(str(uuid.uuid4()), self.h.wait_until)
        self.assertEqual(raised.exception.status, 404)
        with self.assertRaises(HttpError) as raised:
            await self.h.service.sync(str(uuid.uuid4()))
        self.assertEqual(raised.exception.status, 404)

    async def test_get_doc_rejects_deleting_but_allows_ingesting(self):
        self.h.providers.apply_deletes = False
        result = await self.h.ingest()
        detail = await self.h.service.get_doc(result["id"])
        self.assertEqual(detail["chunks"], ["本地测试资料"])
        await self.h.service.delete(result["id"], self.h.wait_until)
        with self.assertRaises(HttpError) as raised:
            await self.h.service.get_doc(result["id"])
        self.assertEqual(raised.exception.status, 409)

    async def test_search_only_returns_indexed_documents_and_valid_chunks(self):
        """检索候选只接受 indexed 文档；删除中/已删除/序号越界的向量都被过滤。"""
        text = "第一段资料。" + "甲" * 320 + "。" + "乙" * 320 + "。"
        result = await self.h.ingest(text)
        self.assertEqual(result["chunks"], 2)
        self.h.providers.publish()
        matches = await self.h.service.search("资料")
        self.assertEqual([hit["chunk_index"] for hit in matches], [0, 1])
        self.assertTrue(all(hit["doc_id"] == result["id"] for hit in matches))
        # 删除中的文档不参与检索
        self.h.providers.apply_deletes = False
        await self.h.service.delete(result["id"], self.h.wait_until)
        self.assertEqual(await self.h.service.search("资料"), [])
        # 残留向量在记录移除后同样不参与检索
        await self.h.service.sync(result["id"])
        self.assertEqual(await self.h.service.search("资料"), [])

    async def test_capacity_counts_every_status_until_confirmed_delete(self):
        self.h.auto_background = False
        first = await self.h.ingest("文" * 900)
        second = await self.h.ingest("文" * 400)
        listing = await self.h.service.list_docs()
        self.assertEqual(listing["used_chunks"], first["chunks"] + second["chunks"])
        await self.h.service.delete(first["id"], self.h.wait_until)
        await self.h.service.sync(first["id"])
        listing = await self.h.service.list_docs()
        self.assertEqual(listing["used_chunks"], second["chunks"])

    async def test_rate_limit_and_quota_cleanup_still_enforced(self):
        """chat/search 限流沿用配额表，超出抛 429。"""
        settings = load_settings(SimpleNamespace(RAG_CHAT_PER_MIN="2"))
        h = Harness(settings)
        scope, ip, salt = "chat", "192.0.2.7", secrets.token_urlsafe(32)
        await h.service.limit(scope, ip, salt)
        await h.service.limit(scope, ip, salt)
        with self.assertRaises(HttpError) as raised:
            await h.service.limit(scope, ip, salt)
        self.assertEqual(raised.exception.status, 429)
        h2 = Harness(Settings(chat_per_min=1))
        await h2.service.limit("chat", "198.51.100.3", salt)
        with self.assertRaises(HttpError) as raised:
            await h2.service.limit("chat", "198.51.100.3", salt)
        self.assertEqual(raised.exception.status, 429)

    async def test_load_settings_drops_removed_tunables(self):
        """移除的 import 限流与整体操作超时不再读取环境。"""
        settings = load_settings(SimpleNamespace(RAG_IMPORT_PER_MIN="9", RAG_OPERATION_TIMEOUT="77"))
        self.assertFalse(hasattr(settings, "import_per_min"))
        self.assertFalse(hasattr(settings, "operation_timeout"))
        self.assertEqual(settings.provider_timeout, 10)
        self.assertEqual(STALE_SECONDS, 600)


class StaleClockTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_uses_status_changed_time_not_updated_at(self):
        """stale 只看进入当前状态的时间；同步重标同状态不重置计时。"""
        h = Harness()
        h.auto_background = False
        result = await h.ingest()
        h.now += STALE_SECONDS - 30
        response = await h.service.sync(result["id"])
        self.assertEqual(response["status"], "ingesting")
        self.assertFalse(response["stale"])
        h.now += 60  # 同步刷新了 updated_at，但 status_changed_at 保持导入时刻
        response = await h.service.sync(result["id"])
        self.assertTrue(response["stale"])
