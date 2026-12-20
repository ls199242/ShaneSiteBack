"""定义 Agent 资源边界，从 Worker 环境读取并校验配置。

核心方法（模块级）：load_settings 返回校验后的不可变配置；其内部 value 读取
并去除字符串首尾空白，number 解析有界数值。
Settings 类：保存模型、循环步数、时长预算、结果截断和限流参数，由 dataclass
生成初始化方法。模型与超时字段与 rag.providers.Providers 的属性约定同名，
可直接注入复用其绑定调用与错误映射。
"""
import math
from dataclasses import dataclass

from core.http import HttpError

GLM_MODEL = "@cf/zai-org/glm-4.7-flash"
MAX_QUESTION_CHARS = 1_000


@dataclass(frozen=True)
class Settings:
    """保存已约定默认值的只读配置；字段范围及相互约束由 load_settings 校验。"""

    llm_model: str = GLM_MODEL
    token_field: str = "max_completion_tokens"
    max_tokens: int = 512
    provider_timeout: float = 10
    generate_timeout: float = 30
    max_steps: int = 6
    time_budget: float = 60
    tool_result_chars: int = 2000
    chat_per_min: int = 3
    chat_per_day: int = 30


def load_settings(env):
    """读取 env 的 AGENT 参数并返回 Settings，不发起外部请求。

    拒绝越界/非有限数值、非法模型或 token 字段，统一抛 503；
    GLM 强制使用 max_completion_tokens，其余模型默认使用 max_tokens。
    provider_timeout 作用于模型单次生成；generate_timeout 为整轮回复等待预算，
    必须不小于前者；max_steps 是单次问答的模型调用轮数上限。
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

    model = value("AGENT_LLM_MODEL", GLM_MODEL)
    if not model.startswith("@cf/") or len(model) > 160 or any(c.isspace() for c in model):
        raise HttpError(503, "配置 AGENT_LLM_MODEL 不合法")
    token_field = value("AGENT_TOKEN_FIELD", "max_completion_tokens" if model == GLM_MODEL else "max_tokens")
    if token_field not in ("max_tokens", "max_completion_tokens"):
        raise HttpError(503, "配置 AGENT_TOKEN_FIELD 不合法")
    if model == GLM_MODEL and token_field != "max_completion_tokens":
        raise HttpError(503, "GLM 需要 max_completion_tokens")
    settings = Settings(
        llm_model=model, token_field=token_field,
        max_tokens=number("AGENT_MAX_TOKENS", 512, 64, 2048),
        provider_timeout=number("AGENT_PROVIDER_TIMEOUT", 10, 1, 30, False),
        generate_timeout=number("AGENT_GENERATE_TIMEOUT", 30, 5, 120, False),
        max_steps=number("AGENT_MAX_STEPS", 6, 1, 12),
        time_budget=number("AGENT_TIME_BUDGET", 60, 10, 300, False),
        tool_result_chars=number("AGENT_TOOL_RESULT_CHARS", 2000, 200, 8000),
        chat_per_min=number("AGENT_CHAT_PER_MIN", 3, 1, 60),
        chat_per_day=number("AGENT_CHAT_PER_DAY", 30, 1, 1000),
    )
    if not settings.generate_timeout >= settings.provider_timeout:
        raise HttpError(503, "AGENT 生成超时必须不小于单次上游超时")
    return settings
