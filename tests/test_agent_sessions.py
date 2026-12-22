"""Agent 会话记忆的离线测试：D1 存储、对话轮独立成行、裁剪、列表排序与 ID 校验。"""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import rag_helpers  # noqa: F401  先行设置 sys.path 并替身 workers 模块
from core.http import HttpError
from modules.agent.sessions import (MAX_MEMORY_TURNS, SESSION_TTL_SECONDS, STORED_TURNS,
                                    TITLE_CHARS, SessionStore, expiry_cutoff, is_expired,
                                    timestamp, turns_as_messages, valid_id)
from rag_helpers import SQLiteD1


def make_store():
    """构造连接真实迁移后 SQLite 的 SessionStore。"""
    return SessionStore(SimpleNamespace(DB=SQLiteD1()))


class ValidIdTests(unittest.TestCase):
    def test_accepts_8_to_64_safe_characters(self):
        """字母数字下划线连字符、8–64 位均合法，返回原值。"""
        self.assertEqual(valid_id("abcd1234"), "abcd1234")
        self.assertEqual(valid_id("a" * 64), "a" * 64)
        self.assertEqual(valid_id("uuid_like-01_X"), "uuid_like-01_X")

    def test_rejects_invalid_shapes_with_400(self):
        """过短、过长、非法字符、非字符串都抛 400。"""
        for bad in ("short", "x" * 65, "带 空格", "含/斜杠", None, 12345):
            with self.assertRaises(HttpError) as caught:
                valid_id(bad, "会话 ID")
            self.assertEqual(caught.exception.status, 400)


class SessionStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_ensure_session_creates_with_title_and_anchor(self):
        """首次 ensure 建行：标题截断、running_run_id 写入、created_at 落定。"""
        store = make_store()
        await store.ensure_session("sup", "hash1", "session01", "很长的标题" * 10, "r" * 32)
        row = await store.session("sup", "hash1", "session01")
        self.assertEqual(len(row["title"]), TITLE_CHARS)
        self.assertEqual(row["running_run_id"], "r" * 32)
        self.assertEqual(row["created_at"], row["updated_at"])

    async def test_ensure_session_keeps_existing_title(self):
        """再次 ensure 只更新锚点与 updated_at，既有标题不被新问题覆盖。"""
        store = make_store()
        await store.ensure_session("sup", "hash1", "session01", "首问", "r1" * 16)
        await store.ensure_session("sup", "hash1", "session01", "第二问", "r2" * 16)
        row = await store.session("sup", "hash1", "session01")
        self.assertEqual(row["title"], "首问")
        self.assertEqual(row["running_run_id"], "r2" * 16)

    async def test_clear_running_releases_only_own_anchor(self):
        """clear_running 仅在锚点仍指向自己时释放；已被新运行接管则保持新锚点。"""
        store = make_store()
        old_run, new_run = "r1" * 16, "r2" * 16
        await store.ensure_session("sup", "hash1", "session01", "标题", old_run)
        await store.clear_running("sup", "hash1", "session01", old_run)
        self.assertIsNone(await store.running_run_id("sup", "hash1", "session01"))
        await store.clear_running("sup", "hash1", "missing000", old_run)
        self.assertIsNone(await store.session("sup", "hash1", "missing000"))
        # 锚点被新运行接管后，旧运行的释放请求不得清掉新锚点
        await store.ensure_session("sup", "hash1", "session01", "标题", new_run)
        await store.clear_running("sup", "hash1", "session01", old_run)
        self.assertEqual(await store.running_run_id("sup", "hash1", "session01"), new_run)

    async def test_turns_are_independent_rows_sorted_by_time(self):
        """每轮对话独立成行，load_turns 按时间旧→新返回并带反序列化的 steps。"""
        db = SQLiteD1()
        store = SessionStore(SimpleNamespace(DB=db))
        prefix = ("sup", "hash1", "session01")
        for index in range(3):
            await store.save_turn(*prefix, f"run{index}", f"问{index}", "答",
                                  [{"tool": f"t{index}"}])
        # save_turn 用落库时刻，测试直接改写 created_at 造出乱序时间线
        for run_id, at in (("run0", "2026-01-03T00:00:00Z"), ("run1", "2026-01-01T00:00:00Z"),
                           ("run2", "2026-01-02T00:00:00Z")):
            db.connection.execute("UPDATE agent_turns SET created_at = ? WHERE run_id = ?",
                                  (at, run_id))
        turns = await store.load_turns(*prefix)
        self.assertEqual([turn["question"] for turn in turns], ["问1", "问2", "问0"])
        self.assertEqual([turn["run_id"] for turn in turns], ["run1", "run2", "run0"])
        self.assertEqual(turns[0]["steps"], [{"tool": "t1"}])

    async def test_save_turn_trims_to_recent_limit(self):
        """超过 STORED_TURNS 轮后只保留最近 50 轮，最旧的被裁剪。"""
        store = make_store()
        prefix = ("sup", "hash1", "session01")
        for index in range(STORED_TURNS + 2):
            await store.save_turn(*prefix, f"run{index:02d}", f"问{index}", "答", [])
        turns = await store.load_turns(*prefix)
        self.assertEqual(len(turns), STORED_TURNS)
        self.assertEqual(turns[0]["question"], "问2")
        self.assertEqual(turns[-1]["question"], f"问{STORED_TURNS + 1}")

    async def test_list_filters_and_sorts_newest_first(self):
        """列表只含指定 slug+用户的会话，按 updated_at 新→旧排序并带 running 标记。"""
        store = make_store()
        await store.ensure_session("sup", "hash1", "session01", "旧会话", "r1" * 16)
        await store.clear_running("sup", "hash1", "session01", "r1" * 16)  # 释放锚点模拟历史会话
        await store.ensure_session("sup", "hash1", "session02", "新会话", "r2" * 16)
        await store.ensure_session("rag", "hash1", "session03", "其他 Agent", "r3" * 16)
        await store.ensure_session("sup", "hash2", "session04", "其他用户", "r4" * 16)
        sessions = await store.list("sup", "hash1")
        self.assertEqual([s["session_id"] for s in sessions], ["session02", "session01"])
        self.assertEqual(sessions[0]["title"], "新会话")
        self.assertTrue(sessions[0]["running"])
        self.assertFalse(sessions[1]["running"])

    async def test_list_fills_defaults_for_missing_title(self):
        """空标题的会话给出兜底标题。"""
        store = make_store()
        await store.ensure_session("sup", "hash1", "session01", "", "r" * 32)
        sessions = await store.list("sup", "hash1")
        self.assertEqual(sessions[0]["title"], "未命名会话")

    async def test_list_excludes_expired_sessions(self):
        """超过保留期（1 小时）未更新的会话不再出现在列表里，新鲜的仍在。"""
        db = SQLiteD1()
        store = SessionStore(SimpleNamespace(DB=db))
        await store.ensure_session("sup", "hash1", "session01", "过期会话", "")
        await store.ensure_session("sup", "hash1", "session02", "新鲜会话", "")
        # 直接改写 updated_at：session01 推到 2 小时前，session02 保持新鲜
        stale = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(
            timespec="seconds").replace("+00:00", "Z")
        db.connection.execute(
            "UPDATE agent_sessions SET updated_at = ? WHERE session_id = 'session01'", (stale,))
        sessions = await store.list("sup", "hash1")
        self.assertEqual([s["session_id"] for s in sessions], ["session02"])


class SessionExpiryTests(unittest.TestCase):
    def test_cutoff_is_one_hour_ago_with_same_format(self):
        """过期边界为当前时间减 1 小时，格式与存储时间串一致（可字典序比较）。"""
        cutoff = expiry_cutoff()
        self.assertEqual(len(cutoff), len(timestamp()))
        self.assertIn("Z", cutoff)

    def test_is_expired_flags_stale_and_missing_times(self):
        """缺失/过短/超期的 updated_at 判过期，1 小时内的判存活。"""
        self.assertTrue(is_expired(None))
        self.assertTrue(is_expired(""))
        self.assertTrue(is_expired("bad-time"))
        self.assertTrue(is_expired("2020-01-01T00:00:00Z"))
        self.assertFalse(is_expired(timestamp()))

    async def test_session_missing_returns_none(self):
        """不存在的会话返回 None，running_run_id 返回 None。"""
        store = make_store()
        self.assertIsNone(await store.session("sup", "hash1", "missing000"))
        self.assertIsNone(await store.running_run_id("sup", "hash1", "missing000"))


class TurnsAsMessagesTests(unittest.TestCase):
    def test_pairs_questions_and_answers(self):
        """问答转 user/assistant 消息对，顺序保持旧→新。"""
        turns = [{"question": "问1", "answer": "答1"}, {"question": "问2", "answer": "答2"}]
        messages = turns_as_messages(turns)
        self.assertEqual([m["role"] for m in messages],
                         ["user", "assistant", "user", "assistant"])
        self.assertEqual(messages[1]["content"], "答1")

    def test_limits_to_recent_turns(self):
        """超过上限只取最近轮。"""
        turns = [{"question": f"问{i}", "answer": f"答{i}"} for i in range(MAX_MEMORY_TURNS + 3)]
        messages = turns_as_messages(turns)
        self.assertEqual(len(messages), MAX_MEMORY_TURNS * 2)
        self.assertEqual(messages[0]["content"], "问3")
        self.assertEqual(messages[-1]["content"], f"答{MAX_MEMORY_TURNS + 2}")

    def test_skips_empty_contents(self):
        """问题与回答都为空的轮次被跳过。"""
        turns = [{"question": "", "answer": ""}, {"question": " ", "answer": " "},
                 {"question": "问", "answer": "答"}]
        messages = turns_as_messages(turns)
        self.assertEqual(messages, [{"role": "user", "content": "问"},
                                    {"role": "assistant", "content": "答"}])


if __name__ == "__main__":
    unittest.main()
