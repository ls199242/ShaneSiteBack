import json

from workers import Response


class HttpError(Exception):
    """在任何地方 raise，入口会统一转成 JSON 错误响应。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def json_response(data, status=200, headers=None):
    h = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        h.update(headers)
    return Response(json.dumps(data, ensure_ascii=False), status=status, headers=h)


def cors_headers(env, origin):
    raw = getattr(env, "ALLOWED_ORIGINS", None) or ""
    allowed = [o.strip() for o in str(raw).split(",") if o.strip()]
    if origin and ("*" in allowed or origin in allowed):
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization",
            "Access-Control-Max-Age": "86400",
            "Vary": "Origin",
        }
    return {"Vary": "Origin"}
