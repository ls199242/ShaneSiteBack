import json
import re
from urllib.parse import parse_qs

from .http import HttpError


async def _finished():
    """已完成的占位协程：交接后台任务后让 await 立即返回。"""


class Ctx:
    """传给每个处理函数的上下文。"""

    def __init__(self, request, env, params, query, exec_ctx=None):
        self.request = request
        self.env = env
        self.params = params  # 路径参数，如 /api/posts/{slug}
        self.query = query    # 查询参数，如 ?page=2 → {"page": "2"}
        self.exec_ctx = exec_ctx  # Worker 执行上下文，用于响应后继续执行后台任务

    def wait_until(self, coro):
        """把协程交给运行时在响应返回后继续执行；无执行上下文时就地等待，保证任务至少执行一次。"""
        wait = getattr(self.exec_ctx, "waitUntil", None) or getattr(self.exec_ctx, "wait_until", None)
        if wait is None:
            return coro
        wait(coro)
        return _finished()

    def header(self, name):
        return self.request.headers.get(name)

    def var(self, name):
        """读取环境变量 / secret，不存在返回 None。"""
        v = getattr(self.env, name, None)
        return None if v is None else str(v)

    async def json(self):
        try:
            body = json.loads(str(await self.request.text()))
        except Exception:
            raise HttpError(400, "请求格式不正确")
        if not isinstance(body, dict):
            raise HttpError(400, "请求格式不正确")
        return body


class Router:
    def __init__(self):
        self._routes = []

    def route(self, method, pattern):
        regex = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "$")

        def deco(fn):
            self._routes.append((method, regex, fn))
            return fn

        return deco

    def get(self, p): return self.route("GET", p)
    def post(self, p): return self.route("POST", p)
    def put(self, p): return self.route("PUT", p)
    def patch(self, p): return self.route("PATCH", p)
    def delete(self, p): return self.route("DELETE", p)

    def match(self, method, path):
        path = path.rstrip("/") or "/"
        path_matched = False
        for m, regex, fn in self._routes:
            hit = regex.match(path)
            if not hit:
                continue
            path_matched = True
            if m == method:
                return fn, hit.groupdict()
        raise HttpError(405 if path_matched else 404, "方法不允许" if path_matched else "接口不存在")


def parse_query(raw: str):
    return {k: v[0] for k, v in parse_qs(raw).items()}
