import hmac

from .http import HttpError


def require_admin(ctx):
    """管理类接口调用：请求头带 Authorization: Bearer <ADMIN_TOKEN>。"""
    expected = ctx.var("ADMIN_TOKEN")
    if not expected:
        raise HttpError(403, "未配置 ADMIN_TOKEN，管理接口已禁用")
    header = ctx.header("Authorization") or ""
    token = header[7:] if header.startswith("Bearer ") else ""
    if not hmac.compare_digest(token.encode(), expected.encode()):
        raise HttpError(401, "未授权")
