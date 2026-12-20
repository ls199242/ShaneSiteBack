"""Agent 工具注册表：工具描述、JSON Schema 参数与统一执行封装。

核心方法（模块级）：build_tools 组装默认工具箱，rag_search 参数可注入替换
（测试用）；search_knowledge 默认实现调用 RAG 公开检索并格式化前若干条。
Tool 类：保存名称、描述、JSON Schema 参数与 async 处理函数（args dict → 文本）。
ToolBox 类：spec() 输出模型 function calling 所需的 tools 描述；execute 把
工具缺失、参数非法、HttpError 及其他异常统一转为错误文本回喂模型，异常细节只进日志。
"""
import traceback

from core.http import HttpError
from . import mocks
from ..rag.service import build_service as rag_build_service

KNOWLEDGE_TOP_K = 3

ORDER_PARAMETERS = {
    "type": "object",
    "properties": {"order_id": {"type": "string", "description": "订单号，如 001"}},
    "required": ["order_id"],
}
QUERY_PARAMETERS = {
    "type": "object",
    "properties": {"query": {"type": "string", "description": "检索问题或关键词"}},
    "required": ["query"],
}


class Tool:
    """单个工具的静态定义，注册后不再修改。"""

    def __init__(self, name, description, parameters, handler):
        self.name, self.description = name, description
        self.parameters, self.handler = parameters, handler


class ToolBox:
    """按名存取工具；execute 保证 loop 不因任何工具失败而中断。"""

    def __init__(self, tools):
        self.tools = list(tools)
        self._by_name = {tool.name: tool for tool in self.tools}

    def spec(self):
        """输出模型 function calling 需要的 tools 描述列表。"""
        return [{"type": "function", "function": {"name": tool.name,
            "description": tool.description, "parameters": tool.parameters}}
            for tool in self.tools]

    async def execute(self, name, args):
        """执行工具并返回文本结果；一切失败转为错误文本并打印堆栈细节。"""
        tool = self._by_name.get(name)
        if tool is None:
            available = "、".join(tool.name for tool in self.tools)
            return f"工具不存在：{name}。可用工具：{available}"
        if not isinstance(args, dict):
            return f"工具 {name} 的参数必须是 JSON 对象"
        try:
            return str(await tool.handler(args))
        except HttpError as exc:
            return f"工具 {name} 执行失败：{exc.message}"
        except Exception as exc:
            print("agent tool error:", name, f"{type(exc).__name__}: {exc!r}"[:400], sep=" | ")
            print(traceback.format_exc(limit=8))
            return f"工具 {name} 执行失败：{type(exc).__name__}"


async def query_order(args):
    """查询订单基本信息。"""
    return mocks.lookup_order(args.get("order_id"))


async def query_ticketing_logs(args):
    """查询出票日志。"""
    return mocks.lookup_ticketing_logs(args.get("order_id"))


async def query_reservation(args):
    """查询预订信息。"""
    return mocks.lookup_reservation(args.get("order_id"))


def build_tools(env, rag_search=None):
    """组装默认工具箱：三个订单 mock 工具加知识库检索；rag_search 供测试注入。

    search_knowledge 默认复用 RAG 公开检索（阈值过滤与 top_k 由 rag 自己保证），
    取前 KNOWLEDGE_TOP_K 条格式化为编号、标题与正文文本；无命中返回明确提示。
    """
    async def search_knowledge(args):
        if rag_search is not None:
            hits = list(await rag_search(dict(args)))
        else:
            service = rag_build_service(env)
            hits = await service.search(str(args.get("query") or ""))
        hits = hits[:KNOWLEDGE_TOP_K]
        if not hits:
            return "知识库中没有找到相关资料。"
        return "\n\n".join(f"【{index}】《{hit['title']}》\n{hit['text']}"
                           for index, hit in enumerate(hits, 1))

    return ToolBox([
        Tool("query_order", "按订单号查询订单基本信息（产品、支付状态、支付时间）",
             ORDER_PARAMETERS, query_order),
        Tool("query_ticketing_logs", "按订单号查询出票日志（发起时间、结果、错误码或票号）",
             ORDER_PARAMETERS, query_ticketing_logs),
        Tool("query_reservation", "按订单号查询预订信息（出票时限、预订有效性）",
             ORDER_PARAMETERS, query_reservation),
        Tool("search_knowledge", "检索团队知识库，获取业务规则等背景资料",
             QUERY_PARAMETERS, search_knowledge),
    ])
