"""Agent 通用循环与流式解析的离线测试：脚本化 chunk 序列与真实 ToolBox。"""
import copy
import unittest

import rag_helpers  # noqa: F401  先行设置 sys.path 并替身 workers 模块
from core.http import HttpError
from modules.agent.llm import StreamParser, _frame_chunks
from modules.agent.loop import EMPTY_REPLY_HINT, STEP_RESULT_CHARS, LoopLimits, run_loop
from modules.agent.tools import Tool, ToolBox

TOOL_PARAMETERS = {"type": "object", "properties": {}, "required": []}


class FakeChat:
    """脚本化模型回复：按轮返回 chunk 序列并记录每轮请求；元素为异常时直接抛出。"""

    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.requests = []

    async def __call__(self, messages, tool_choice="auto"):
        self.requests.append({"messages": copy.deepcopy(messages), "tool_choice": tool_choice})
        for chunk in self.rounds.pop(0):
            if isinstance(chunk, Exception):
                raise chunk
            yield copy.deepcopy(chunk)


class FakeClock:
    """按预设序列返回时间，用于验证时间预算检查。"""

    def __init__(self, times):
        self.times, self.calls = list(times), []

    def __call__(self):
        self.calls.append(self.times.pop(0))
        return self.calls[-1]


def demo_toolbox(handler=None):
    """构造带单个演示工具的真实 ToolBox。"""
    async def default(args):
        return f"结果:{args.get('order_id')}"

    return ToolBox([Tool("demo_tool", "演示工具", TOOL_PARAMETERS, handler or default)])


def call(name="demo_tool", args=None):
    return {"name": name, "args": args if args is not None else {"order_id": "001"}}


def tool_chunk(calls):
    return {"tool_calls": calls}


LIMITS = LoopLimits(max_steps=3, time_budget=60, tool_result_chars=2000)


class AgentLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_answer_without_tool_calls(self):
        """首轮直接回答：返回答案与空步骤，delta 事件已实时下发。"""
        chat, tools = FakeChat([[{"content": "最终回答"}]]), demo_toolbox()
        events = []

        async def emit(event):
            events.append(event)

        result = await run_loop(chat, tools, "系统提示", "问题", LIMITS, emit=emit)
        self.assertEqual(result, {"answer": "最终回答", "steps": []})
        self.assertEqual(events, [{"type": "delta", "text": "最终回答"}])
        self.assertEqual(chat.requests[0]["tool_choice"], "auto")
        self.assertEqual(chat.requests[0]["messages"][0]["role"], "system")
        self.assertEqual(chat.requests[0]["messages"][-1]["content"], "问题")

    async def test_history_inserted_between_system_and_question(self):
        """会话历史插在系统提示与当前问题之间。"""
        chat = FakeChat([[{"content": "好"}]])
        history = [{"role": "user", "content": "上一问"},
                   {"role": "assistant", "content": "上一答"}]
        await run_loop(chat, demo_toolbox(), "系统提示", "新问题", LIMITS, history=history)
        messages = chat.requests[0]["messages"]
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "user"])

    async def test_tool_call_then_answer_roundtrip(self):
        """工具调用 → 结果回填 → 回答：消息形状与事件顺序符合契约。"""
        chat = FakeChat([[{"content": "查一下"}, tool_chunk([call(args={"order_id": "001"})])],
                         [{"content": "结论"}]])
        events = []

        async def emit(event):
            events.append(event)

        result = await run_loop(chat, demo_toolbox(), "系统提示", "问题", LIMITS, emit=emit)
        self.assertEqual(result["answer"], "结论")
        self.assertEqual(result["steps"], [{"tool": "demo_tool", "args": {"order_id": "001"},
                                            "result": "结果:001", "thought": "查一下"}])
        self.assertEqual([event["type"] for event in events],
                         ["delta", "step", "delta"])
        second = chat.requests[1]["messages"]
        self.assertEqual(second[-2]["role"], "assistant")
        self.assertEqual(second[-2]["tool_calls"][0]["function"]["name"], "demo_tool")
        self.assertEqual(second[-2]["tool_calls"][0]["function"]["arguments"], '{"order_id": "001"}')
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(second[-1]["content"], "结果:001")

    async def test_multiple_tool_calls_in_one_round(self):
        """一轮多个工具调用：每条调用独立回填一条工具消息并各记一步。"""
        chat = FakeChat([[tool_chunk([call(args={"order_id": "001"}), call(args={"order_id": "002"})])],
                         [{"content": "完"}]])
        result = await run_loop(chat, demo_toolbox(), "系统提示", "问题", LIMITS)
        self.assertEqual(len(result["steps"]), 2)
        self.assertEqual([step["result"] for step in result["steps"]], ["结果:001", "结果:002"])

    async def test_last_round_forces_direct_answer(self):
        """末轮强制 tool_choice="none"：不额外消耗轮数即可拿到最终回答。"""
        chat = FakeChat([[tool_chunk([call()])], [{"content": "基于已有信息回答"}]])
        result = await run_loop(chat, demo_toolbox(), "系统提示", "问题",
                                LoopLimits(max_steps=2, time_budget=60, tool_result_chars=2000))
        self.assertEqual(result["answer"], "基于已有信息回答")
        self.assertEqual([r["tool_choice"] for r in chat.requests], ["auto", "none"])

    async def test_max_steps_exhausted_raises(self):
        """末轮仍返回工具调用：执行后以轮数上限 502 收场。"""
        chat, tools = FakeChat([[tool_chunk([call()])]]), demo_toolbox()
        with self.assertRaises(HttpError) as caught:
            await run_loop(chat, tools, "系统提示", "问题",
                           LoopLimits(max_steps=1, time_budget=60, tool_result_chars=2000))
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("上限", caught.exception.message)

    async def test_time_budget_exceeded_raises_504(self):
        """时钟越过预算：下一轮开始前抛 504，不再调用模型。"""
        chat = FakeChat([[tool_chunk([call()])], [{"content": "结论"}]])
        with self.assertRaises(HttpError) as caught:
            await run_loop(chat, demo_toolbox(), "系统提示", "问题",
                           LoopLimits(max_steps=3, time_budget=10, tool_result_chars=2000),
                           clock=FakeClock([0, 100]))
        self.assertEqual(caught.exception.status, 504)
        self.assertEqual(len(chat.requests), 0)

    async def test_empty_answer_retries_once_then_succeeds(self):
        """空回答视为无效输出：回填纠正提示后重试一次即成功。"""
        chat = FakeChat([[], [{"content": "好的回答"}]])
        result = await run_loop(chat, demo_toolbox(), "系统提示", "问题", LIMITS)
        self.assertEqual(result["answer"], "好的回答")
        self.assertEqual(chat.requests[1]["messages"][-1]["role"], "user")
        self.assertEqual(chat.requests[1]["messages"][-1]["content"], EMPTY_REPLY_HINT)

    async def test_two_empty_answers_raise(self):
        """连续两次空回答：抛 502，不再继续。"""
        chat = FakeChat([[], [], [{"content": "不该被消费"}]])
        with self.assertRaises(HttpError) as caught:
            await run_loop(chat, demo_toolbox(), "系统提示", "问题", LIMITS)
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(len(chat.requests), 2)

    async def test_think_blocks_stripped_from_answer_and_thought(self):
        """思考段落不出现在回答与步骤 thought 中。"""
        chat = FakeChat([[{"content": "<think>推理</think>查一下"}, tool_chunk([call()])],
                         [{"content": "<think>推理</think>结论"}]])
        result = await run_loop(chat, demo_toolbox(), "系统提示", "问题", LIMITS)
        self.assertEqual(result["answer"], "结论")
        self.assertEqual(result["steps"][0]["thought"], "查一下")

    async def test_tool_result_truncated_for_model_and_display(self):
        """超长工具结果按限制截断：喂回模型带截断标记，步骤展示截到展示上限。"""
        async def long_result(args):
            return "x" * 3000

        chat = FakeChat([[tool_chunk([call()])], [{"content": "结论"}]])
        result = await run_loop(chat, demo_toolbox(long_result), "系统提示", "问题",
                                LoopLimits(max_steps=3, time_budget=60, tool_result_chars=100))
        self.assertEqual(len(result["steps"][0]["result"]), STEP_RESULT_CHARS)
        fed_back = chat.requests[1]["messages"][-1]["content"]
        self.assertEqual(len(fed_back), 100 + len("\n…（结果过长已截断）"))
        self.assertTrue(fed_back.endswith("已截断）"))

    async def test_unknown_tool_fed_back_as_error_text(self):
        """不存在的工具不炸请求：错误文本回填为工具结果并记入步骤。"""
        chat = FakeChat([[tool_chunk([call(name="nope")])], [{"content": "结论"}]])
        result = await run_loop(chat, demo_toolbox(), "系统提示", "问题", LIMITS)
        self.assertEqual(result["answer"], "结论")
        self.assertIn("工具不存在：nope", result["steps"][0]["result"])
        self.assertIn("demo_tool", chat.requests[1]["messages"][-1]["content"])

    async def test_emit_failure_stops_loop(self):
        """订阅方断开导致 emit 抛异常时终止循环，不再调用工具。"""
        chat = FakeChat([[{"content": "查一下"}, tool_chunk([call()])], [{"content": "结论"}]])

        async def broken_emit(event):
            raise RuntimeError("client gone")

        with self.assertRaises(RuntimeError):
            await run_loop(chat, demo_toolbox(), "系统提示", "问题", LIMITS, emit=broken_emit)
        self.assertEqual(len(chat.requests), 1)


class StreamParserTests(unittest.TestCase):
    """流式 chunk 归一化：文本增量、tool_calls 按 index 累积与失败边界。"""

    def test_text_deltas_from_response_field(self):
        """Workers AI 绑定形状：response 字段即文本增量。"""
        parser = StreamParser()
        self.assertEqual(parser.feed({"response": "你"}), "你")
        self.assertEqual(parser.feed({"response": "好"}), "好")
        self.assertEqual(parser.finish(), ("你好", []))

    def test_text_deltas_from_choices_delta(self):
        """OpenAI 风格：choices[0].delta.content 为文本增量。"""
        parser = StreamParser()
        self.assertEqual(parser.feed({"choices": [{"delta": {"content": "结论"}}]}), "结论")
        self.assertEqual(parser.finish(), ("结论", []))

    def test_tool_calls_accumulate_arguments_by_index(self):
        """同 index 的 arguments 片段拼接，id/名称取首个非空值。"""
        parser = StreamParser()
        parser.feed({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "call_1", "function": {"name": "query_order", "arguments": ""}}]}}]})
        parser.feed({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": '{"order_'}}]}}]})
        parser.feed({"choices": [{"delta": {"tool_calls": [
            {"index": 0, "function": {"arguments": 'id": "001"}'}}]}}]})
        self.assertEqual(parser.finish()[0], "")
        self.assertEqual(parser.finish()[1],
                         [{"id": "call_1", "name": "query_order", "args": {"order_id": "001"}}])

    def test_top_level_tool_calls_with_object_arguments(self):
        """顶层 tool_calls 且 arguments 已是 dict 时原样保留。"""
        parser = StreamParser()
        parser.feed({"tool_calls": [{"function": {"name": "query_order", "arguments": {"order_id": "002"}}}]})
        self.assertEqual(parser.finish()[1],
                         [{"id": None, "name": "query_order", "args": {"order_id": "002"}}])

    def test_broken_arguments_degrade_to_empty_dict(self):
        """arguments 不是合法 JSON 时降级为空 dict，由工具侧报缺少参数。"""
        parser = StreamParser()
        parser.feed({"tool_calls": [{"function": {"name": "query_order", "arguments": "{order_id: 001"}}]})
        self.assertEqual(parser.finish()[1][0]["args"], {})

    def test_empty_slot_skipped_and_missing_name_raises(self):
        """仅含 index 的空片段跳过；有内容但无名称抛 502。"""
        parser = StreamParser()
        parser.feed({"tool_calls": [{"index": 0}]})
        self.assertEqual(parser.finish()[1], [])
        parser.feed({"tool_calls": [{"index": 1, "function": {"arguments": "{}"}}]})
        with self.assertRaises(HttpError) as caught:
            parser.finish()
        self.assertEqual(caught.exception.status, 502)

    def test_frame_chunks_skip_done_and_invalid_lines(self):
        """SSE 帧解析跳过 [DONE] 与非法 JSON 行。"""
        frame = 'data: [DONE]\ndata: {"response": "hi"}\ndata: 垃圾\n\n'
        self.assertEqual(_frame_chunks(frame), [{"response": "hi"}])


if __name__ == "__main__":
    unittest.main()
