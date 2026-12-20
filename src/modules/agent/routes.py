"""注册 Agent HTTP 接口：发起运行、订阅进度流、会话列表与详情。

核心方法（模块级）：limited 创建服务并消耗配额。
register：chat 校验限流后立即返回 run_id，执行由 wait_until 后台任务完成；
events 把订阅转发到该运行 Durable Object 的 SSE（实例名含 user_hash，天然隔离，
实例是否存在由 DO 侧判定）；sessions 两个只读接口按 IP 哈希读取会话，不扣配额。
错误统一交入口处理。
"""
from urllib.parse import quote

from core.http import HttpError
from ..rag.routes import read_json
from .service import build_service


async def limited(ctx, scope):
    """创建服务并扣指定 scope 的 IP 分钟/全站日配额，成功返回服务；缺 IP 归入 unknown。"""
    service = build_service(ctx.env)
    await service.limit(scope, ctx.header("CF-Connecting-IP") or "unknown", ctx.var("IP_SALT"))
    return service


def _origin_ip(ctx):
    """调用方 IP 与 UA 无关地取请求头，缺省归入 unknown。"""
    return ctx.header("CF-Connecting-IP") or "unknown"


def register(r):
    """向传入路由器注册 Agent handler，无返回值；注册时不访问模型、D1 或事件通道。"""
    @r.post("/api/agent/{slug}/chat")
    async def chat(ctx):
        """发起一次运行：限流与校验后立即返回 run_id，执行与推送由后台任务完成。"""
        service = await limited(ctx, "chat")
        body = await read_json(ctx)
        run, user_hash = await service.start_run(
            ctx.params["slug"], body.get("question"), body.get("session_id"),
            _origin_ip(ctx), ctx.var("IP_SALT"))
        await ctx.wait_until(service.execute_run(run, user_hash))
        return {"run_id": run.run_id, "session_id": run.session_id}

    @r.get("/api/agent/{slug}/runs/{run_id}/events")
    async def run_events(ctx):
        """SSE 订阅运行进度：转发到该运行 Durable Object 的回放+实时跟随流。"""
        service = build_service(ctx.env)
        _, name = await service.subscribe(
            ctx.params["slug"], ctx.params["run_id"],
            _origin_ip(ctx), ctx.var("IP_SALT"))
        namespace = getattr(ctx.env, "AGENT_RUN", None)
        if namespace is None:
            raise HttpError(503, "Agent 运行通道未配置（AGENT_RUN）")
        stub = namespace.getByName(name)
        origin = ctx.header("Origin") or ""
        return await stub.fetch(f"https://do/events?origin={quote(origin, safe='')}")

    @r.get("/api/agent/{slug}/sessions")
    async def list_sessions(ctx):
        """按调用方 IP 哈希列出该 Agent 下的会话摘要，只读不扣配额。"""
        service = build_service(ctx.env)
        return {"sessions": await service.list_sessions(
            ctx.params["slug"], _origin_ip(ctx), ctx.var("IP_SALT"))}

    @r.get("/api/agent/{slug}/sessions/{session_id}")
    async def get_session(ctx):
        """返回会话完整轮次与 running 运行摘要，供历史回放与恢复订阅；不存在 404。"""
        service = build_service(ctx.env)
        return await service.get_session(
            ctx.params["slug"], ctx.params["session_id"],
            _origin_ip(ctx), ctx.var("IP_SALT"))
