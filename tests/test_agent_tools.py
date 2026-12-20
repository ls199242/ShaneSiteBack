"""Agent 工具与 mock 数据测试：内存数据、ToolBox 失败转文本与 RAG 检索注入。"""
import unittest

import rag_helpers  # noqa: F401  先行设置 sys.path 并替身 workers 模块
from core.http import HttpError
from modules.agent.mocks import lookup_order, lookup_reservation, lookup_ticketing_logs
from modules.agent.tools import Tool, ToolBox, build_tools

TOOL_PARAMETERS = {"type": "object", "properties": {}, "required": []}


class MockLookupTests(unittest.TestCase):
    def test_order_001_mirrors_homepage_demo(self):
        """001 场景与首页演示一致：已支付、出票失败超时错误码、预订时限。"""
        self.assertIn("订单 001 · 国际机票", lookup_order("001"))
        self.assertIn("支付时间 10:18:06", lookup_order("001"))
        self.assertIn("10:18:09 发起出票 · 失败", lookup_ticketing_logs("001"))
        self.assertIn("TICKETING_TIME_LIMIT_EXPIRED", lookup_ticketing_logs("001"))
        self.assertIn("出票时限 10:15:00", lookup_reservation("001"))

    def test_order_002_is_success_case(self):
        """002 为正常出票对照，包含票号。"""
        self.assertIn("票号 999-2100-002", lookup_ticketing_logs("002"))

    def test_unknown_and_missing_order_ids_return_hint_text(self):
        """未知订单与缺失订单号返回提示文本，不抛异常。"""
        self.assertEqual(lookup_order("999"), "订单不存在：999")
        self.assertEqual(lookup_ticketing_logs(None), "缺少订单号")
        self.assertEqual(lookup_reservation(""), "缺少订单号")
        self.assertEqual(lookup_order(1), "订单不存在：1")


class ToolBoxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        async def ok(args):
            return f"结果:{args.get('order_id')}"

        async def http_fail(args):
            raise HttpError(400, "参数不合法")

        async def crash(args):
            raise RuntimeError("boom")

        self.toolbox = ToolBox([
            Tool("ok", "正常工具", TOOL_PARAMETERS, ok),
            Tool("http_fail", "HttpError 工具", TOOL_PARAMETERS, http_fail),
            Tool("crash", "异常工具", TOOL_PARAMETERS, crash),
        ])

    async def test_unknown_tool_returns_error_listing_available(self):
        """工具不存在返回错误文本并列出可用工具，不抛异常。"""
        result = await self.toolbox.execute("nope", {})
        self.assertIn("工具不存在：nope", result)
        self.assertIn("ok", result)

    async def test_non_dict_args_rejected_with_text(self):
        """参数不是 JSON 对象返回错误文本。"""
        self.assertIn("参数必须是 JSON 对象", await self.toolbox.execute("ok", "001"))

    async def test_http_error_and_crash_become_error_text(self):
        """HttpError 转为公开文案；其他异常只留类型名，细节不外泄。"""
        self.assertEqual(await self.toolbox.execute("http_fail", {}), "工具 http_fail 执行失败：参数不合法")
        result = await self.toolbox.execute("crash", {})
        self.assertEqual(result, "工具 crash 执行失败：RuntimeError")

    def test_spec_matches_function_calling_shape(self):
        """spec() 输出 function calling 需要的 type/function/name/description/parameters。"""
        spec = self.toolbox.spec()
        self.assertEqual(spec[0]["type"], "function")
        self.assertEqual(spec[0]["function"]["name"], "ok")
        self.assertEqual(spec[0]["function"]["description"], "正常工具")
        self.assertEqual(spec[0]["function"]["parameters"], TOOL_PARAMETERS)


class BuildToolsTests(unittest.IsolatedAsyncioTestCase):
    def test_default_toolbox_has_four_tools_with_schema(self):
        """默认工具箱含三个订单工具与知识库检索，订单工具共用订单号参数。"""
        box = build_tools(None)
        names = [tool.name for tool in box.tools]
        self.assertEqual(names, ["query_order", "query_ticketing_logs",
                                 "query_reservation", "search_knowledge"])
        for tool in box.tools[:3]:
            self.assertEqual(tool.parameters["required"], ["order_id"])

    async def test_search_knowledge_formats_injected_results(self):
        """注入替身检索函数时，结果格式化为编号、标题与正文。"""
        async def fake_search(args):
            self.assertEqual(args, {"query": "出票时限"})
            return [{"title": "出票规则", "text": "时限 10:15:00"}]

        box = build_tools(None, rag_search=fake_search)
        result = await box.execute("search_knowledge", {"query": "出票时限"})
        self.assertEqual(result, "【1】《出票规则》\n时限 10:15:00")

    async def test_search_knowledge_without_hits_returns_hint(self):
        """检索无命中返回明确提示，模型可据此告知用户。"""
        async def empty_search(args):
            return []

        box = build_tools(None, rag_search=empty_search)
        result = await box.execute("search_knowledge", {"query": "不存在的话题"})
        self.assertEqual(result, "知识库中没有找到相关资料。")


if __name__ == "__main__":
    unittest.main()
