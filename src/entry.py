"""hiBack Worker 入口，加载模块路由，统一处理 CORS、响应封装和错误。

核心方法（按类）：Default.fetch 接收 Worker 请求，处理预检、分发路由并返回 JSON 响应。
模块加载时遍历 MODULES 注册接口；新功能在 modules/ 实现并加入该清单。
业务鉴权、限流及请求体验证由各路由负责，入口不解析业务正文。
"""
from urllib.parse import urlparse

from workers import Response, WorkerEntrypoint

from core.http import HttpError, cors_headers, json_response
from core.router import Ctx, Router, parse_query
from modules import agent, guestbook, health, rag, stats
from modules.agent.run_do import AgentRunDO  # noqa: F401  Durable Object 类须经入口模块导出

MODULES = [health, stats, guestbook, rag, agent]  # 以后加：blog ...

router = Router()
for module in MODULES:
    module.register(router)


class Default(WorkerEntrypoint):
    """Cloudflare 调用的入口类，使用实例 env 向业务路由传递绑定和配置。"""

    async def fetch(self, request):
        """接收 HTTP 请求并返回带 CORS 头的响应，OPTIONS 直接返回空正文 204。

        其他请求解析路径/查询参数并调用 handler；handler 返回的 workers.Response
        （流式响应）直接放行，普通结果默认 200，二元组指定状态码。
        HttpError 保留公开消息和状态；其他异常仅记录细节日志，对外返回通用 500。
        """
        cors = cors_headers(self.env, request.headers.get("Origin"))
        if request.method == "OPTIONS":  # 浏览器跨域预检
            return Response("", status=204, headers=cors)
        try:
            url = urlparse(request.url)
            handler, params = router.match(request.method, url.path)
            ctx = Ctx(request, self.env, params, parse_query(url.query), getattr(self, "ctx", None))
            result = await handler(ctx)
            if isinstance(result, Response):  # 流式响应自带头，直接返回
                return result
            data, status = result if isinstance(result, tuple) else (result, 200)
            return json_response(data, status, cors)
        except HttpError as e:
            return json_response({"error": e.message}, e.status, cors)
        except Exception as e:  # 细节只进日志，用户只看到通用提示
            print("unhandled error:", repr(e))
            return json_response({"error": "服务器出错了，请稍后再试"}, 500, cors)
