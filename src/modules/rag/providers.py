"""适配 Workers AI 和 Vectorize 绑定，统一转换、超时及上游结果校验。

核心方法（模块级）：to_js/to_py 转换跨运行时数据；vector_ids 生成确定性切片 ID；
brief 描述参数/结果的类型与规模（不导出正文与向量值）；extract_answer 提取模型回答。
JS/Pyodide 依赖只在调用转换器时导入。
Providers 类：
- __init__ 注入绑定、配置及转换器；call 调用绑定并映射错误，失败打印完整堆栈。
- embed 分批生成并校验固定维度向量；upsert/query 写入或检索向量。
- delete/get_vectors 提交删除或按 ID 读取向量，单次 id 数受平台限制，自动按
  VECTOR_ID_BATCH 分批；返回原始结果，不追踪凭据。
- generate 按配置调用非流式模型并提取回答。
upsert/delete 的受理即视为已提交，最终可见性由手动同步确认。
"""
import asyncio
import math
import traceback

from core.http import HttpError
from .config import EMBEDDING_DIMENSIONS, EMBEDDING_MODEL, VECTOR_ID_BATCH


def to_js(value):
    """将 Python 值转为 JS 值，字典使用普通对象；调用时才加载 Worker 运行时依赖。"""
    from js import Object
    from pyodide.ffi import to_js as convert
    return convert(value, dict_converter=Object.fromEntries)


def to_py(value):
    """原样返回常见 Python 容器/标量或 None，其余值交由 D1 转换器转为 Python 数据。"""
    if isinstance(value, (dict, list, str, int, float, bool)) or value is None:
        return value
    from core.db import to_py as convert
    return convert(value)


def brief(value, depth=1):
    """参数/结果摘要：类型加规模，最多两层；字符串与向量值不进入日志正文。"""
    try:
        size = len(value)
    except TypeError:
        return type(value).__name__
    if isinstance(value, str):
        return f"str({size})"
    if isinstance(value, dict):
        if depth <= 0 or not size:
            return f"dict({size})"
        inner = ",".join(f"{key}={brief(item, depth - 1)}" for key, item in list(value.items())[:8])
        return f"dict({size}:{inner})"
    if isinstance(value, (list, tuple)):
        if depth <= 0 or not size:
            return f"list({size})"
        return f"list({size}:{brief(value[0], depth - 1)})"
    return f"{type(value).__name__}({size})"


def vector_ids(doc_id, count):
    """按文档 ID 和切片数生成从零编号的确定性 ID 列表，供索引核验及删除。"""
    return [f"{doc_id}:{index}" for index in range(count)]


def extract_answer(result):
    """从 response 或首个 choice 的 content/text 提取去空白回答，无可用字符串抛 502。

    解析失败时打印完整原始响应供排查；content 为空且 finish_reason 为 length
    时，提示生成预算被截断（推理模型常见），指向 RAG_MAX_TOKENS 配置。
    """
    def fail():
        print("rag model answer parse error:", repr(result)[:1200])
        shape = brief(result, 2)[:160]
        if isinstance(result, dict):
            for choice in result.get("choices") or []:
                if isinstance(choice, dict) and choice.get("finish_reason") == "length":
                    raise HttpError(502,
                        f"无法解析模型回答（{shape}）：生成预算可能被推理过程耗尽，请调大 RAG_MAX_TOKENS") from None
        raise HttpError(502, f"无法解析模型回答（{shape}）")

    if isinstance(result, dict):
        answer = result.get("response")
        if isinstance(answer, str) and answer.strip():
            return answer.strip()
        choices = result.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            first = choices[0]
            message = first.get("message")
            answer = message.get("content") if isinstance(message, dict) else first.get("text")
            if isinstance(answer, str) and answer.strip():
                return answer.strip()
    fail()


class Providers:
    """封装有单次超时的外部调用，错误文案用 label 标注来源模块。"""

    def __init__(self, env, settings, encode=to_js, decode=to_py, label="RAG"):
        """保存环境、配置、可注入的数据转换器及模块标签，初始化不触发绑定调用。"""
        self.env, self.settings = env, settings
        self.encode, self.decode = encode, decode
        self.label = label

    async def call(self, binding, method, *args, timeout=None, decode=True):
        """调用指定绑定方法并返回解码结果；等待受 timeout 限制，缺省用 provider_timeout。

        绑定缺失抛 503，超时抛 504，其余上游异常打印完整异常与堆栈后抛 502，
        错误信息附带绑定、方法和异常摘要，便于排查；已有 HttpError 直接传播。
        decode=False 保留原始 JS 返回值（如流式调用的 ReadableStream）。
        """
        wait = self.settings.provider_timeout if timeout is None else timeout
        try:
            target = getattr(self.env, binding, None)
            if target is None:
                raise HttpError(503, f"未配置 {binding} 绑定")
            result = await asyncio.wait_for(getattr(target, method)(*args), timeout=wait)
            return self.decode(result) if decode else result
        except HttpError:
            raise
        except asyncio.TimeoutError:
            raise HttpError(504, f"{self.label} 上游请求超时") from None
        except Exception as exc:
            print(f"{self.label} provider error:", f"{binding}.{method}", brief(list(args)),
                  f"{type(exc).__name__}: {exc!r}"[:800], sep=" | ")
            print(traceback.format_exc(limit=8))
            cause = f"{binding}.{method}: {type(exc).__name__}: {str(exc)[:120]}"
            raise HttpError(502, f"{self.label} 上游服务失败（{cause}）") from None

    async def embed(self, texts):
        """按配置分批调用固定 embedding 模型，返回与输入文本同序的 1024 维向量列表。

        空输入不调用上游；数量、维度或有限数值校验失败抛 502，布尔值不视为数值。
        """
        vectors = []
        for start in range(0, len(texts), self.settings.embedding_batch):
            batch = texts[start:start + self.settings.embedding_batch]
            result = await self.call("AI", "run", EMBEDDING_MODEL, self.encode({"text": batch}))
            data = result.get("data") if isinstance(result, dict) else None
            if not isinstance(data, list) or len(data) != len(batch):
                raise HttpError(502, "embedding 返回数量错误")
            for vector in data:
                if (not isinstance(vector, list) or len(vector) != EMBEDDING_DIMENSIONS
                        or any(type(n) not in (int, float) or not math.isfinite(n) for n in vector)):
                    raise HttpError(502, "embedding 返回维度或数值错误")
            vectors.extend(data)
        return vectors

    async def upsert(self, doc_id, vectors):
        """按确定性 ID 提交向量，metadata 只记录归属文档和切片序号。"""
        ids = vector_ids(doc_id, len(vectors))
        await self.call("RAG_INDEX", "upsert", self.encode([
            {"id": ids[index], "values": vector,
             "metadata": {"doc_id": doc_id, "chunk_index": index}}
            for index, vector in enumerate(vectors)]))

    async def query(self, vector):
        """检索输入向量的候选，返回带 metadata 的列表，不返回向量值。

        候选数为业务 top_k 的三倍且最多 50；列表形状异常抛 502，逐项过滤留给服务层。
        """
        result = await self.call("RAG_INDEX", "query", self.encode(vector), self.encode({
            "topK": min(self.settings.top_k * 3, 50), "returnMetadata": "all", "returnValues": False}))
        matches = result.get("matches") if isinstance(result, dict) else None
        if not isinstance(matches, list):
            raise HttpError(502, "向量检索返回格式错误")
        return matches

    async def delete(self, ids):
        """按 ID 提交向量删除；单次 id 数有上限，自动分批提交，由手动同步确认可见性。"""
        for start in range(0, len(ids), VECTOR_ID_BATCH):
            await self.call("RAG_INDEX", "deleteByIds",
                self.encode(ids[start:start + VECTOR_ID_BATCH]))

    async def get_vectors(self, ids):
        """按 ID 读取当前可见向量列表，用于写入/删除确认；单次 id 数有上限，分批读取后合并校验。"""
        result = []
        for start in range(0, len(ids), VECTOR_ID_BATCH):
            batch = await self.call("RAG_INDEX", "getByIds",
                self.encode(ids[start:start + VECTOR_ID_BATCH]))
            if not isinstance(batch, list):
                print("rag vector read shape error: RAG_INDEX.getByIds", brief(batch, 2)[:600])
                raise HttpError(502, f"向量同步返回格式错误（{brief(batch, 2)[:160]}）")
            result.extend(batch)
        if (any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or item["id"] not in ids for item in result)
                or len({item["id"] for item in result}) != len(result)):
            print("rag vector read shape error: RAG_INDEX.getByIds", brief(result, 2)[:600])
            raise HttpError(502, f"向量同步返回格式错误（{brief(result, 2)[:160]}）")
        return result

    async def generate(self, messages):
        """将消息列表交给配置的模型做非流式生成，按指定 token 字段限额并返回回答字符串。

        GLM 等推理模型默认开启思考（chat_template_kwargs.enable_thinking 默认 true），
        推理会耗尽生成预算导致 content 为空；知识库问答是抽取式回答，直接关闭推理。
        LLM 生成耗时远高于向量调用，等待预算用独立的 generate_timeout。
        """
        result = await self.call("AI", "run", self.settings.llm_model, self.encode({
            "messages": messages, "stream": False,
            self.settings.token_field: self.settings.max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
        }), timeout=self.settings.generate_timeout)
        return extract_answer(result)
