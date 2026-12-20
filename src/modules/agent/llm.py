"""Agent 的模型流式对话适配层：组装 Workers AI 流式请求并归一化输出。

核心方法（模块级）：strip_think 剥离思考段落；_chunks 把 JS ReadableStream 或
JS 异步可迭代统一为 Python 值序列；_frame_deltas 解析 SSE 文本帧里的 data 行；
StreamParser.feed/finish 累积 chunk（文本增量兼容 response 与 choices[].delta，
tool_calls 兼容顶层与 choices[].delta.tool_calls，按 index 累积 arguments 片段），
finish 返回 (content, tool_calls)，形状与旧非流式解析一致。
ChatClient 类：复用 rag.providers.Providers 的绑定调用与错误映射，chat_stream 以
异步生成器产出 {"content": 增量} 与结束时可选的 {"tool_calls": 调用列表}。
"""
import json
import re

from core.http import HttpError
from ..rag.providers import Providers, brief

THINK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.S | re.I)


def strip_think(text):
    """剥离 <think> 思考段落并去除首尾空白，与 RAG 问答的公开行为一致。"""
    return THINK_RE.sub("", text).strip()


def _fail():
    """工具调用缺少合法名称时抛协议错误。"""
    raise HttpError(502, "无法解析模型响应（工具调用缺少名称）")


def _normalize_call(raw, index):
    """把单个工具调用归一为 {"id", "name", "args"}；缺少合法名称视为协议失败。

    兼容 function 包裹与顶层字段两种写法；arguments 是 JSON 字符串时解析，
    缺失、解析失败或不是对象一律降级为空 dict，交给工具侧报"缺少参数"。
    """
    if not isinstance(raw, dict):
        _fail()
    function = raw.get("function")
    function = function if isinstance(function, dict) else {}
    name = function.get("name") or raw.get("name")
    if not isinstance(name, str) or not name.strip():
        _fail()
    args = function.get("arguments", raw.get("arguments"))
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            args = None
    if not isinstance(args, dict):
        args = {}
    call_id = raw.get("id")
    return {"id": call_id if isinstance(call_id, str) and call_id else None,
            "name": name.strip(), "args": args}


def _fail_unparsed(result):
    """打印完整原始响应供排查后抛 502，摘要不含正文内容。"""
    print("agent model response parse error:", repr(result)[:1200])
    raise HttpError(502, f"无法解析模型响应（{brief(result, 2)[:160]}）")


class StreamParser:
    """累积流式 chunk；feed 返回文本增量，finish 输出完整内容与工具调用。"""

    def __init__(self):
        self._parts = []
        self._calls = {}

    def feed(self, chunk):
        """消费一个已解析的 chunk dict，返回本 chunk 携带的文本增量（可为空）。"""
        delta = ""
        if not isinstance(chunk, dict):
            return delta
        value = chunk.get("response")
        if isinstance(value, str):
            delta += value
        choices = chunk.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            delta_choice = choices[0].get("delta")
            delta_choice = delta_choice if isinstance(delta_choice, dict) else {}
            text = delta_choice.get("content")
            if isinstance(text, str):
                delta += text
            self._accumulate(delta_choice.get("tool_calls"))
        self._accumulate(chunk.get("tool_calls"))
        if delta:
            self._parts.append(delta)
        return delta

    def _accumulate(self, raw_calls):
        """按 index 累积工具调用片段：名称取首个非空值，arguments 字符串拼接。"""
        if not isinstance(raw_calls, list):
            return
        for raw in raw_calls:
            if not isinstance(raw, dict):
                continue
            index = raw.get("index")
            if not isinstance(index, int) or index < 0:
                index = len(self._calls)
            function = raw.get("function")
            function = function if isinstance(function, dict) else {}
            slot = self._calls.setdefault(index, {"id": None, "name": None,
                                                  "arguments": "", "object": None})
            call_id = raw.get("id")
            if isinstance(call_id, str) and call_id:
                slot["id"] = call_id
            name = function.get("name") or raw.get("name")
            if isinstance(name, str) and name and slot["name"] is None:
                slot["name"] = name
            arguments = function.get("arguments", raw.get("arguments"))
            if isinstance(arguments, str):
                slot["arguments"] += arguments
            elif isinstance(arguments, dict) and slot["object"] is None:
                slot["object"] = arguments

    def finish(self):
        """结束流：返回 (content, tool_calls)；缺少名称的非空调用抛 502。"""
        content = "".join(self._parts)
        calls = []
        for index in sorted(self._calls):
            slot = self._calls[index]
            raw = {"id": slot["id"], "function": {"name": slot["name"],
                   "arguments": slot["object"] if slot["object"] is not None
                   else slot["arguments"]}}
            if slot["name"] is None and not slot["arguments"] and slot["object"] is None:
                continue  # 空片段（如仅含 index 占位）直接跳过
            calls.append(_normalize_call(raw, index))
        return content, calls


async def _chunks(stream):
    """把 Workers AI 流式返回统一为 Python 值序列（字节/字符串/已解析 dict）。

    ReadableStream 走 getReader 逐块读取，读取结束释放锁；JS 异步可迭代对象
    直接 for-await；chunk 值经 to_py 转换，兼容 dict 形状与 dict 属性形状。
    """
    reader = stream.getReader() if hasattr(stream, "getReader") else None
    if reader is None:
        async for part in stream:
            yield part
        return
    try:
        while True:
            part = await reader.read()
            done = part.get("done") if isinstance(part, dict) else part.done
            if done:
                return
            value = part.get("value") if isinstance(part, dict) else part.value
            yield value.to_py() if hasattr(value, "to_py") else value
    finally:
        release = getattr(reader, "releaseLock", None)
        if release:
            try:
                release()
            except Exception:
                pass


def _frame_chunks(frame):
    """解析一个 SSE 帧，返回其中的 chunk dict 列表；跳过 [DONE] 与非法行。"""
    chunks = []
    for line in frame.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            chunks.append(json.loads(payload))
        except ValueError:
            continue
    return chunks


class ChatClient:
    """基于 rag Providers 的模型流式对话客户端，不持有对话历史。"""

    def __init__(self, env, settings):
        self.settings = settings
        self.providers = Providers(env, settings, label="Agent")

    async def chat_stream(self, messages, tools, tool_choice="auto"):
        """一次流式对话：yield {"content": 增量}，有工具调用时最后 yield {"tool_calls": …}。

        tools 为工具描述列表（ToolBox.spec()），为空时不携带工具参数；
        tool_choice 传 "none" 用于末轮强制模型直接作答。SSE 文本帧与已解析
        dict 形状的 chunk 都能消费。
        """
        payload = {
            "messages": messages, "stream": True,
            self.settings.token_field: self.settings.max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if tools:
            payload.update(tools=tools, tool_choice=tool_choice, parallel_tool_calls=False)
        stream = await self.providers.call("AI", "run", self.settings.llm_model,
            self.providers.encode(payload), timeout=self.settings.generate_timeout, decode=False)
        parser, buffer = StreamParser(), ""
        async for value in _chunks(stream):
            if isinstance(value, dict):
                delta = parser.feed(value)
                if delta:
                    yield {"content": delta}
                continue
            if isinstance(value, (bytes, bytearray, memoryview)):
                buffer += bytes(value).decode("utf-8", "replace")
            elif isinstance(value, str):
                buffer += value
            else:
                _fail_unparsed(value)
            while "\n\n" in buffer:
                frame, buffer = buffer.split("\n\n", 1)
                for chunk in _frame_chunks(frame):
                    delta = parser.feed(chunk)
                    if delta:
                        yield {"content": delta}
        for chunk in _frame_chunks(buffer):  # 流结束时残留的最后一帧
            delta = parser.feed(chunk)
            if delta:
                yield {"content": delta}
        content, calls = parser.finish()
        if calls:
            yield {"tool_calls": calls}
