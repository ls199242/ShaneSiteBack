"""hiBack 入口：只负责 CORS、路由分发和统一错误处理。
新功能请在 modules/ 下新建文件，并在下面的 MODULES 里登记。"""
from urllib.parse import urlparse

from workers import Response, WorkerEntrypoint

from core.http import HttpError, cors_headers, json_response
from core.router import Ctx, Router, parse_query
from modules import guestbook, health, stats

MODULES = [health, stats, guestbook]  # 以后加：blog, agent ...

router = Router()
for module in MODULES:
    module.register(router)


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        cors = cors_headers(self.env, request.headers.get("Origin"))
        if request.method == "OPTIONS":  # 浏览器跨域预检
            return Response("", status=204, headers=cors)
        try:
            url = urlparse(request.url)
            handler, params = router.match(request.method, url.path)
            result = await handler(Ctx(request, self.env, params, parse_query(url.query)))
            data, status = result if isinstance(result, tuple) else (result, 200)
            return json_response(data, status, cors)
        except HttpError as e:
            return json_response({"error": e.message}, e.status, cors)
        except Exception as e:  # 细节只进日志，用户只看到通用提示
            print("unhandled error:", repr(e))
            return json_response({"error": "服务器出错了，请稍后再试"}, 500, cors)
