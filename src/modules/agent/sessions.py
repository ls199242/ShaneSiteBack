"""Agent 会话记忆：D1 存储、按用户哈希隔离、多会话与最近轮次管理。

核心方法（模块级）：valid_id 校验会话/运行 ID 格式（参与表键拼接，必须收口）；
timestamp 生成 UTC ISO 时间字符串；turns_as_messages 把对话轮转为插在系统提示
与当前问题之间的 user/assistant 消息序列。
SessionStore 类：会话表 agent_sessions 只存标题与 running_run_id 锚点
（ensure_session 以 ON CONFLICT 一步建会话并打锚点，clear_running 仅在锚点仍
指向自己时释放，防旧运行清掉新运行的锚点）；会话保留 SESSION_TTL_SECONDS，
过期后列表不再返回、详情返回 404；每轮
对话独立成行写入 agent_turns（run_id 主键，永不覆盖），save_turn 后裁剪仅保留
最近 STORED_TURNS 轮；load_turns 按时间旧→新返回。D1 强一致，服务端直读即可
获得完整上下文，无需客户端携带历史。
"""
import json
import re
from datetime import datetime, timedelta, timezone

from core.db import all_rows, execute, one_row
from core.http import HttpError

MAX_MEMORY_TURNS = 10
STORED_TURNS = 50
TITLE_CHARS = 40
SESSION_TTL_SECONDS = 3600
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def valid_id(value, name="id"):
    """校验会话/运行 ID：8–64 位字母数字下划线连字符，非法抛 400。"""
    if not isinstance(value, str) or not ID_RE.match(value):
        raise HttpError(400, f"{name} 格式不合法")
    return value


def timestamp():
    """UTC 秒级 ISO 时间字符串。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def expiry_cutoff():
    """过期会话的 updated_at 边界（同格式 ISO 串，可与存储值直接字典序比较）。"""
    moment = datetime.now(timezone.utc) - timedelta(seconds=SESSION_TTL_SECONDS)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def is_expired(updated_at):
    """会话是否已过保留期：updated_at 缺失/解析不出即视为过期。"""
    if not isinstance(updated_at, str) or len(updated_at) < 19:
        return True
    try:
        moment = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    age = (datetime.now(timezone.utc) - moment).total_seconds()
    return age > SESSION_TTL_SECONDS


def turns_as_messages(turns, limit=MAX_MEMORY_TURNS):
    """把对话轮转为消息序列：跳过空项，取最近 limit 轮。"""
    messages = []
    for turn in turns[-limit:]:
        if isinstance(turn.get("question"), str) and turn["question"].strip():
            messages.append({"role": "user", "content": turn["question"]})
        if isinstance(turn.get("answer"), str) and turn["answer"].strip():
            messages.append({"role": "assistant", "content": turn["answer"]})
    return messages


class SessionStore:
    """基于 D1 的会话存储；binding 缺失时由 service 跳过会话功能。"""

    def __init__(self, env):
        self.env = env

    async def ensure_session(self, slug, user_hash, session_id, title, running_run_id):
        """创建或更新会话：写 running 锚点、刷新 updated_at，标题为空时以首题入题。

        ON CONFLICT 更新时标题只在原值为空（新会话首问）才覆盖，保留用户可见的既有标题。
        """
        moment = timestamp()
        await execute(self.env, """
            INSERT INTO agent_sessions (slug, user_hash, session_id, title, running_run_id,
                                        created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug, user_hash, session_id) DO UPDATE SET
                running_run_id = excluded.running_run_id,
                updated_at = excluded.updated_at,
                title = CASE WHEN agent_sessions.title = '' THEN excluded.title
                             ELSE agent_sessions.title END
            """, slug, user_hash, session_id, title[:TITLE_CHARS],
            running_run_id, moment, moment)

    async def clear_running(self, slug, user_hash, session_id, run_id):
        """仅当锚点仍指向 run_id 时释放并刷新 updated_at；锚点已被新运行接管则无操作。"""
        await execute(self.env, """
            UPDATE agent_sessions SET running_run_id = NULL, updated_at = ?
            WHERE slug = ? AND user_hash = ? AND session_id = ? AND running_run_id = ?
            """, timestamp(), slug, user_hash, session_id, run_id)

    async def session(self, slug, user_hash, session_id):
        """读取单条会话记录 dict；不存在返回 None。"""
        return await one_row(self.env, """
            SELECT session_id, title, running_run_id, created_at, updated_at
            FROM agent_sessions
            WHERE slug = ? AND user_hash = ? AND session_id = ?
            """, slug, user_hash, session_id)

    async def running_run_id(self, slug, user_hash, session_id):
        """会话当前进行中的 run_id；无进行中运行或会话不存在返回 None。"""
        row = await self.session(slug, user_hash, session_id)
        return (row or {}).get("running_run_id") or None

    async def list(self, slug, user_hash, limit=STORED_TURNS):
        """列出用户在某 Agent 下未过期的会话摘要，按 updated_at 新→旧排序。"""
        rows = await all_rows(self.env, """
            SELECT session_id, title, running_run_id, updated_at FROM agent_sessions
            WHERE slug = ? AND user_hash = ? AND updated_at >= ?
            ORDER BY updated_at DESC, rowid DESC LIMIT ?
            """, slug, user_hash, expiry_cutoff(), limit)
        return [{"session_id": row["session_id"],
                 "title": row["title"] or "未命名会话",
                 "updated_at": row["updated_at"] or "",
                 "running": bool(row["running_run_id"])} for row in rows]

    async def save_turn(self, slug, user_hash, session_id, run_id, question, answer, steps):
        """追加一轮对话为独立行（run_id 主键，永不覆盖），并裁剪仅保留最近 50 轮。"""
        await execute(self.env, """
            INSERT INTO agent_turns (run_id, slug, user_hash, session_id, question, answer,
                                     steps, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, run_id, slug, user_hash, session_id, question, answer,
            json.dumps(steps, ensure_ascii=False), timestamp())
        await execute(self.env, """
            DELETE FROM agent_turns WHERE slug = ? AND user_hash = ? AND session_id = ?
              AND run_id NOT IN (
                SELECT run_id FROM agent_turns
                WHERE slug = ? AND user_hash = ? AND session_id = ?
                ORDER BY created_at DESC, rowid DESC LIMIT ?)
            """, slug, user_hash, session_id, slug, user_hash, session_id, STORED_TURNS)

    async def load_turns(self, slug, user_hash, session_id, limit=STORED_TURNS):
        """返回会话最近 limit 轮，按时间旧→新排序；steps 反序列化为列表。"""
        rows = await all_rows(self.env, """
            SELECT run_id, question, answer, steps, created_at FROM agent_turns
            WHERE slug = ? AND user_hash = ? AND session_id = ?
            ORDER BY created_at DESC, rowid DESC LIMIT ?
            """, slug, user_hash, session_id, limit)
        turns = []
        for row in reversed(rows):
            try:
                steps = json.loads(row.get("steps") or "[]")
            except ValueError:
                steps = []
            turns.append({"run_id": row["run_id"], "question": row["question"],
                          "answer": row["answer"], "steps": steps,
                          "at": row["created_at"]})
        return turns
