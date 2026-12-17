"""定义 RAG 资源边界，从 Worker 环境读取并校验配置。

核心方法（模块级）：load_settings 返回校验后的不可变配置；其内部 value 读取
并去除字符串首尾空白，number 解析有界数值。
Settings 类：保存模型、容量、超时和限流参数，由 dataclass 生成初始化方法。
STALE_SECONDS 是写入/删除确认的兜底时限，超时后管理端展示手动兜底按钮。
"""
import math
from dataclasses import dataclass

from core.http import HttpError

EMBEDDING_MODEL = "@cf/baai/bge-m3"
EMBEDDING_DIMENSIONS = 1024
GLM_MODEL = "@cf/zai-org/glm-4.7-flash"
MAX_CHARS = 10_000
MAX_DOCUMENT_CHUNKS = 32
MAX_BODY_BYTES = 98_304
MAX_QUESTION_CHARS = 1_000
STALE_SECONDS = 600
# 问答资料选取：检索结果先按相关性阈值过滤，再最多取前 N 片送给 LLM。
ANSWER_MIN_SCORE = 0.6
ANSWER_TOP_K = 3
# Vectorize getByIds/deleteByIds 单次 id 上限（超限报 code 40007）；按 20 自动分批。
VECTOR_ID_BATCH = 20


@dataclass(frozen=True)
class Settings:
    """保存已约定默认值的只读配置；字段范围及相互约束由 load_settings 校验。"""

    max_chunks: int = 2000
    llm_model: str = GLM_MODEL
    token_field: str = "max_completion_tokens"
    max_tokens: int = 512
    min_score: float = 0.35
    top_k: int = 5
    embedding_batch: int = 4
    provider_timeout: float = 10
    generate_timeout: float = 30
    chat_per_min: int = 5
    chat_per_day: int = 100
    search_per_min: int = 10
    search_per_day: int = 100


def load_settings(env):
    """读取 env 的 RAG 参数并返回 Settings，不发起外部请求。

    拒绝越界/非有限数值、非法模型或 token 字段，统一抛 503；
    GLM 强制使用 max_completion_tokens，其余模型默认使用 max_tokens。
    provider_timeout 作用于向量读写等快速调用；generate_timeout 作用于 LLM
    生成（输出预算大、耗时更长），必须不小于前者。
    """
    def value(name, default):
        """按属性名读取环境值，缺失或为 None 时用默认值，返回去除首尾空白的字符串。"""
        raw = getattr(env, name, None)
        return str(default if raw is None else raw).strip()

    def number(name, default, low, high, integer=True):
        """将环境值转为整数或浮点数；仅接受闭区间内有限值，否则抛配置错误 503。"""
        raw = value(name, default)
        try:
            result = int(raw) if integer else float(raw)
            if not math.isfinite(result) or not low <= result <= high:
                raise ValueError()
        except (ValueError, OverflowError):
            raise HttpError(503, f"配置 {name} 不合法") from None
        return result

    model = value("RAG_LLM_MODEL", GLM_MODEL)
    if not model.startswith("@cf/") or len(model) > 160 or any(c.isspace() for c in model):
        raise HttpError(503, "配置 RAG_LLM_MODEL 不合法")
    token_field = value("RAG_TOKEN_FIELD", "max_completion_tokens" if model == GLM_MODEL else "max_tokens")
    if token_field not in ("max_tokens", "max_completion_tokens"):
        raise HttpError(503, "配置 RAG_TOKEN_FIELD 不合法")
    if model == GLM_MODEL and token_field != "max_completion_tokens":
        raise HttpError(503, "GLM 需要 max_completion_tokens")
    settings = Settings(
        max_chunks=number("RAG_MAX_CHUNKS", 2000, 1, 2000),
        llm_model=model, token_field=token_field,
        max_tokens=number("RAG_MAX_TOKENS", 512, 64, 2048),
        min_score=number("RAG_MIN_SCORE", 0.35, 0, 1, False),
        top_k=number("RAG_TOP_K", 5, 1, 10),
        embedding_batch=number("RAG_EMBEDDING_BATCH", 4, 1, 8),
        provider_timeout=number("RAG_PROVIDER_TIMEOUT", 10, 1, 30, False),
        generate_timeout=number("RAG_GENERATE_TIMEOUT", 30, 5, 120, False),
        **{f"{scope}_per_{period}": number(
            f"RAG_{scope.upper()}_PER_{period.upper()}", default, 1, maximum)
           for scope, minute, day in (("chat", 5, 100), ("search", 10, 100))
           for period, default, maximum in (("min", minute, 60), ("day", day, 1000))},
    )
    if not settings.generate_timeout >= settings.provider_timeout:
        raise HttpError(503, "RAG 生成超时必须不小于单次上游超时")
    return settings
