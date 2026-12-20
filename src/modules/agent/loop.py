"""Agent 通用执行循环："模型 → 工具 → 再模型"的有限轮次编排。

核心方法（模块级）：run_loop 是唯一入口，注入 chat（异步迭代器：yield
{"content": 增量} 与可选 {"tool_calls": 调用列表}）、ToolBox、系统提示、用户
问题、LoopLimits 与可选 emit 事件回调，返回 {"answer", "steps"}；不 import 任何
Workers 或业务模块，新增 Agent 不需要改这里。
限制：总轮数 max_steps（末轮强制 tool_choice="none" 直接作答）、clock 时间预算
time_budget、喂回模型的单条工具结果 tool_result_chars 截断、steps 展示结果
STEP_RESULT_CHARS 截断；连续两次无效输出抛 HttpError(502)。
emit 收到 {"type":"delta","text"}（每轮文本增量）与 {"type":"step",…}（工具完成），
emit 抛异常即终止循环（订阅方已全部断开且无法继续）。
"""
import json
import time
from dataclasses import dataclass

from core.http import HttpError
from .llm import strip_think

STEP_RESULT_CHARS = 800
EMPTY_REPLY_HINT = "回复不能为空。请基于已获取的信息直接给出最终中文回答。"


@dataclass(frozen=True)
class LoopLimits:
    """循环硬限制：模型调用轮数、总时长预算与单条工具结果截断。"""

    max_steps: int
    time_budget: float
    tool_result_chars: int


def _assistant_message(content, calls):
    """把模型的工具调用轮回填为 assistant 消息；arguments 固定为 JSON 字符串。"""
    entries = []
    for call in calls:
        entry = {"type": "function", "function": {
            "name": call["name"], "arguments": json.dumps(call["args"], ensure_ascii=False)}}
        if call.get("id"):
            entry["id"] = call["id"]
        entries.append(entry)
    return {"role": "assistant", "content": content, "tool_calls": entries}


def _tool_message(call, result):
    """工具结果消息：有 id 时带 tool_call_id，另附 name 便于模型对齐。"""
    message = {"role": "tool", "name": call["name"], "content": result}
    if call.get("id"):
        message["tool_call_id"] = call["id"]
    return message


async def run_loop(chat, tools, system_prompt, question, limits, emit=None, history=(),
                   clock=time.monotonic):
    """执行"模型 ↔ 工具"循环直到给出最终回答或触发限制。

    history 为往轮的 user/assistant 消息（会话记忆上下文），插在系统提示与当前
    问题之间。每轮开始前检查时钟预算，超时抛 504；最后一轮强制
    tool_choice="none"，让模型基于已收集的信息直接回答，而不是以"轮数用尽"报错
    收场。steps 每项 {"tool", "args", "result", "thought"}，result 按展示上限
    截断。无工具调用但回答为空视为无效输出，连续两次抛 HttpError(502)。
    """
    messages = [{"role": "system", "content": system_prompt}, *history,
                {"role": "user", "content": question}]
    steps, bad_rounds = [], 0
    deadline = clock() + limits.time_budget
    for round_index in range(limits.max_steps):
        if clock() > deadline:
            raise HttpError(504, "Agent 处理超时，请稍后再试")
        forced_last = round_index == limits.max_steps - 1
        buffer, calls = [], None
        async for chunk in chat(messages, "none" if forced_last else "auto"):
            if not isinstance(chunk, dict):
                continue
            if "tool_calls" in chunk:
                calls = chunk["tool_calls"]
                continue
            text = chunk.get("content")
            if isinstance(text, str) and text:
                buffer.append(text)
                if emit is not None:
                    await emit({"type": "delta", "text": text})
        content = "".join(buffer)
        if not calls:
            answer = strip_think(content)
            if answer:
                return {"answer": answer, "steps": steps}
            bad_rounds += 1
            if bad_rounds >= 2:
                raise HttpError(502, "Agent 未能给出有效回答，请稍后再试或换个问法")
            messages += [{"role": "assistant", "content": content},
                         {"role": "user", "content": EMPTY_REPLY_HINT}]
            continue
        bad_rounds = 0
        thought = strip_think(content)
        messages.append(_assistant_message(content, calls))
        for call in calls:
            result = await tools.execute(call["name"], call["args"])
            fed_back = result[:limits.tool_result_chars]
            if len(result) > limits.tool_result_chars:
                fed_back += "\n…（结果过长已截断）"
            messages.append(_tool_message(call, fed_back))
            step = {"tool": call["name"], "args": call["args"],
                    "result": result[:STEP_RESULT_CHARS], "thought": thought}
            steps.append(step)
            if emit is not None:
                await emit({"type": "step", **step})
    raise HttpError(502, f"排查轮数达到上限（{limits.max_steps}），请换个问法或缩小问题范围")
