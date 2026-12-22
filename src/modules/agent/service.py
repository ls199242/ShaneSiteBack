"""Agent 问答编排：运行生命周期、会话记忆与限流的组装入口。

核心方法（模块级）：build_service 按环境组装服务；DB 缺失时运行仅走事件日志，
会话接口返回空列表或 404。
AgentService 类：
- limit 扣减 IP 分钟与全站日配额；用户身份只保存加盐 hash。
- start_run 校验并创建运行：给会话建行并打 running_run_id 锚点（D1 强一致）、
  同步推送题面 start 事件到该运行的 Durable Object，立即返回 (run, user_hash)，
  不调用模型。
- execute_run 在后台执行循环：从 D1 直读会话历史、经 RunSink 把 delta/step 事件
  推给该运行的 Durable Object（不可达只降级不中断），终态先落 D1（turn 独立成行、
  清 running 锚点）再发布终态事件；失败不向调用方抛错。
- subscribe 返回该运行的 DO 实例名（含 user_hash，天然隔离）；事件流由 routes
  直接转发 DO 的 SSE。
- list_sessions/get_session 提供会话列表与详情，详情含 running 运行的题面进度。
"""
import hashlib
import time
import traceback
import uuid
from datetime import datetime, timezone

from core.http import HttpError
from .agents import AGENTS
from .config import MAX_QUESTION_CHARS, load_settings
from .llm import ChatClient
from .loop import LoopLimits, run_loop
from .repository import Repository
from .run_do import run_object_name
from .sessions import SessionStore, is_expired, timestamp, turns_as_messages, valid_id
from .tools import build_tools

# running 锚点指向的运行超过该秒数仍未终态，视为执行方已死，读取时顺手自愈。
STALE_RUN_SECONDS = 600


class RunSpec:
    """一次运行的标识与题面；事件本体保存在该运行的 Durable Object 里。"""

    def __init__(self, run_id, slug, session_id, user_hash, question, created_at):
        self.run_id, self.slug = run_id, slug
        self.session_id, self.user_hash = session_id, user_hash
        self.question, self.created_at = question, created_at


class RunSink:
    """向运行事件日志 DO 推事件的出口；DO 不可达时静默降级，运行仍落 D1。"""

    def __init__(self, namespace, name):
        self.stub = namespace.getByName(name) if namespace is not None else None

    async def publish(self, event):
        """推一个事件；失败只记日志——订阅端退化、D1 数据不受影响。"""
        if self.stub is None:
            return
        try:
            await self.stub.append(event)
        except Exception as exc:
            print("agent run publish error:", f"{type(exc).__name__}: {exc!r}"[:200])


class AgentService:
    """以可注入的仓储、模型客户端、工具箱、会话存储与事件通道执行有限操作。"""

    def __init__(self, repository, chat, tools, settings,
                 sessions=None, run_ns=None, clock=time.time):
        self.repo, self.chat, self.tools = repository, chat, tools
        self.settings, self.clock = settings, clock
        self.sessions, self.run_ns = sessions, run_ns

    def now(self):
        return int(self.clock())

    def _user_hash(self, ip, salt):
        """调用方身份哈希；缺 IP_SALT 抛 503，不保存明文 IP。"""
        if not salt:
            raise HttpError(503, "Agent 需要配置 IP_SALT")
        return hashlib.sha256((salt + "\0" + ip).encode()).hexdigest()

    async def limit(self, scope, ip, salt):
        """消耗 IP 分钟及全站日配额，只保存加盐哈希。"""
        digest = self._user_hash(ip, salt)
        now = self.now()
        minute = await self.repo.consume(f"{scope}:ip:{digest}:{now // 60}",
            self.settings.chat_per_min, (now // 60 + 1) * 60)
        if not minute:
            raise HttpError(429, "请求次数已达上限，请稍后再试")
        day = await self.repo.consume(f"{scope}:day:{now // 86400}",
            self.settings.chat_per_day, (now // 86400 + 1) * 86400)
        await self.repo.cleanup_usage(now)
        if not day:
            raise HttpError(429, "请求次数已达上限，请稍后再试")

    async def start_run(self, slug, question, session_id, ip, salt):
        """校验并创建一次后台运行，返回 (run, user_hash)；不调用模型、不扣配额。

        会话记忆由服务端从 D1 直读（强一致），客户端无需携带历史。
        """
        spec = AGENTS.get(slug)
        if spec is None:
            raise HttpError(404, "Agent 不存在")
        if not isinstance(question, str) or not 1 <= len(question.strip()) <= MAX_QUESTION_CHARS:
            raise HttpError(400, f"问题需要 1–{MAX_QUESTION_CHARS} 个字符")
        question = question.strip()
        if session_id is not None:
            valid_id(session_id, "会话 ID")
            if self.sessions is None:
                raise HttpError(503, "Agent 未配置会话存储（DB）")
        user_hash = self._user_hash(ip, salt)
        run = RunSpec(uuid.uuid4().hex, slug, session_id, user_hash, question, timestamp())
        if run.session_id is not None:
            await self.sessions.ensure_session(run.slug, user_hash, run.session_id,
                                               run.question, run.run_id)
        # 题面在返回 run_id 前同步入日志：订阅端从首个请求起就有数据，不受冷启动影响
        await RunSink(self.run_ns, run_object_name(user_hash, run.run_id)).publish(
            {"type": "start", "question": run.question, "created_at": run.created_at})
        return run, user_hash

    async def execute_run(self, run, user_hash):
        """后台执行运行；终态事件在持久化完成后发布，任何失败不向调用方抛错。"""
        sink = RunSink(self.run_ns, run_object_name(user_hash, run.run_id))
        try:
            await self._execute(run, sink)
        except HttpError as exc:
            await self._terminate(run, exc.message, sink)
        except Exception as exc:
            print("agent run error:", f"{type(exc).__name__}: {exc!r}"[:400])
            print(traceback.format_exc(limit=8))
            await self._terminate(run, "Agent 处理失败，请稍后再试", sink)

    async def _execute(self, run, sink):
        spec = AGENTS[run.slug]
        history = await self._history(run)
        limits = LoopLimits(
            max_steps=spec.max_steps or self.settings.max_steps,
            time_budget=self.settings.time_budget,
            tool_result_chars=self.settings.tool_result_chars)

        def chat_call(messages, tool_choice="auto"):
            """把工具描述与模型客户端绑定为 loop 的 chat 契约（messages, tool_choice）。"""
            return self.chat.chat_stream(messages, self.tools.spec(), tool_choice)

        result = await run_loop(chat_call, self.tools, spec.system_prompt, run.question,
                                limits, emit=sink.publish, history=history)
        await self._complete(run, result, sink)

    async def _history(self, run):
        """会话记忆上下文：D1 强一致直读最近 MAX_MEMORY_TURNS 轮。"""
        if run.session_id is None or self.sessions is None:
            return []
        try:
            turns = await self.sessions.load_turns(run.slug, run.user_hash, run.session_id)
        except Exception as exc:
            print("agent session load error:", f"{type(exc).__name__}: {exc!r}"[:200])
            return []
        return turns_as_messages(turns)

    async def _complete(self, run, result, sink):
        """终态落库（会话追加 + 清 running 锚点）后发布 done，订阅端拿到即已持久化。"""
        if run.session_id is not None and self.sessions is not None:
            try:
                await self.sessions.save_turn(run.slug, run.user_hash, run.session_id,
                                              run.run_id, run.question,
                                              result["answer"], result["steps"])
                await self.sessions.clear_running(run.slug, run.user_hash,
                                                  run.session_id, run.run_id)
            except Exception as exc:
                print("agent session save error:", f"{type(exc).__name__}: {exc!r}"[:200])
        await sink.publish({"type": "done", "answer": result["answer"],
                            "steps": result["steps"]})

    async def _terminate(self, run, message, sink):
        """失败终态：清会话 running 锚点，再发布 error 事件。"""
        if run.session_id is not None and self.sessions is not None:
            try:
                await self.sessions.clear_running(run.slug, run.user_hash,
                                                  run.session_id, run.run_id)
            except Exception as exc:
                print("agent session clear error:", f"{type(exc).__name__}: {exc!r}"[:200])
        await sink.publish({"type": "error", "message": message})

    async def subscribe(self, slug, run_id, ip, salt):
        """定位运行进度：返回该运行的 DO 实例名（含 user_hash，天然隔离）。

        实例是否真实存在由 DO 侧判定（空日志 404），这里只做 ID 合法性校验。
        """
        if AGENTS.get(slug) is None:
            raise HttpError(404, "Agent 不存在")
        valid_id(run_id, "运行 ID")
        user_hash = self._user_hash(ip, salt)
        return "do", run_object_name(user_hash, run_id)

    async def list_sessions(self, slug, ip, salt):
        """列出调用方在某 Agent 下的会话摘要；未配置存储返回空列表。"""
        if AGENTS.get(slug) is None:
            raise HttpError(404, "Agent 不存在")
        if self.sessions is None:
            return []
        return await self.sessions.list(slug, self._user_hash(ip, salt))

    async def get_session(self, slug, session_id, ip, salt):
        """返回会话详情：聚合全部对话轮（旧→新）与 running 运行摘要，不存在/过期 404。"""
        if AGENTS.get(slug) is None:
            raise HttpError(404, "Agent 不存在")
        if self.sessions is None:
            raise HttpError(404, "会话不存在或已过期")
        valid_id(session_id, "会话 ID")
        user_hash = self._user_hash(ip, salt)
        data = await self.sessions.session(slug, user_hash, session_id)
        if not isinstance(data, dict) or is_expired(data.get("updated_at")):
            raise HttpError(404, "会话不存在或已过期")
        try:
            turns = await self.sessions.load_turns(slug, user_hash, session_id)
        except Exception:
            turns = []
        return {"session_id": session_id, "title": data.get("title") or "",
                "updated_at": data.get("updated_at") or "", "turns": turns,
                "running": await self._running_view(slug, data.get("running_run_id"),
                                                    user_hash, session_id)}

    async def _running_view(self, slug, run_id, user_hash, session_id):
        """running_run_id 锚点指向的进行中运行摘要；发现僵尸锚点时顺手自愈。

        自愈规则：DO 无状态（空日志）或已终态，说明运行早已结束而锚点未清，直接
        释放锚点；状态仍是 running 但超过 STALE_RUN_SECONDS 无终态，视为执行方
        已被平台回收（waitUntil 30s 上限/请求被取消），向事件日志补一条 error
        终态让跟随端立即收尾，并释放锚点。DO 瞬时不可达则不动锚点。
        """
        if not isinstance(run_id, str) or not run_id or self.run_ns is None:
            return None
        try:
            stub = self.run_ns.getByName(run_object_name(user_hash, run_id))
            state = await stub.get_state()
        except Exception as exc:
            print("agent run state error:", f"{type(exc).__name__}: {exc!r}"[:200])
            return None
        if not state or state.get("status") != "running":
            await self._release_anchor(slug, user_hash, session_id, run_id)
            return None
        if self._run_stale(state.get("created_at")):
            await self._release_anchor(slug, user_hash, session_id, run_id)
            try:
                await stub.append({"type": "error", "message": "运行超时中断，请重新提问"})
            except Exception as exc:
                print("agent run heal error:", f"{type(exc).__name__}: {exc!r}"[:200])
            return None
        return {"run_id": run_id, "question": state.get("question") or "",
                "steps": state.get("steps") or []}

    def _run_stale(self, created_at):
        """运行创建时刻距今是否超过 STALE_RUN_SECONDS；时间缺失时不判死。"""
        if not isinstance(created_at, str) or len(created_at) < 19:
            return False
        try:
            moment = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except ValueError:
            return False
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return self.now() - moment.timestamp() > STALE_RUN_SECONDS

    async def _release_anchor(self, slug, user_hash, session_id, run_id):
        """僵尸锚点自愈：仅当锚点仍指向该运行时清掉，失败只记日志。"""
        if self.sessions is None:
            return
        try:
            await self.sessions.clear_running(slug, user_hash, session_id, run_id)
        except Exception as exc:
            print("agent session heal error:", f"{type(exc).__name__}: {exc!r}"[:200])


def build_service(env):
    """按环境组装限流仓储、模型客户端、工具箱、D1 会话存储与运行事件通道。"""
    settings = load_settings(env)
    has_db = getattr(env, "DB", None) is not None
    return AgentService(Repository(env), ChatClient(env, settings), build_tools(env), settings,
                        sessions=SessionStore(env) if has_db else None,
                        run_ns=getattr(env, "AGENT_RUN", None))
