import hashlib

from core.auth import require_admin
from core.db import all_rows, one_row
from core.http import HttpError

MAX_NAME = 30
MAX_CONTENT = 500
PAGE_SIZE = 30
COOLDOWN_SECONDS = 30


def register(r):
    @r.get("/api/messages")
    async def list_messages(ctx):
        rows = await all_rows(
            ctx.env,
            "SELECT id, name, content, created_at FROM messages ORDER BY id DESC LIMIT ?",
            PAGE_SIZE,
        )
        return {"messages": rows}

    @r.post("/api/messages")
    async def create_message(ctx):
        body = await ctx.json()

        # 蜜罐字段：真人看不到，机器人填了就假装成功
        if body.get("website"):
            return {"ok": True}, 201

        name = " ".join(str(body.get("name", "")).split())
        content = str(body.get("content", "")).strip()
        if not 1 <= len(name) <= MAX_NAME:
            raise HttpError(400, f"名字需要 1–{MAX_NAME} 个字符")
        if not 1 <= len(content) <= MAX_CONTENT:
            raise HttpError(400, f"留言需要 1–{MAX_CONTENT} 个字符")

        ip = ctx.header("CF-Connecting-IP") or "unknown"
        salt = ctx.var("IP_SALT") or "guestbook"
        ip_hash = hashlib.sha256((salt + ip).encode()).hexdigest()[:32]

        recent = await one_row(
            ctx.env,
            "SELECT 1 AS hit FROM messages WHERE ip_hash = ? AND created_at > datetime('now', ?) LIMIT 1",
            ip_hash,
            f"-{COOLDOWN_SECONDS} seconds",
        )
        if recent:
            raise HttpError(429, "留言太频繁了，稍等一会儿再试")

        row = await one_row(
            ctx.env,
            "INSERT INTO messages (name, content, ip_hash) VALUES (?, ?, ?) "
            "RETURNING id, name, content, created_at",
            name,
            content,
            ip_hash,
        )
        return {"message": row}, 201

    @r.delete("/api/messages/{id}")
    async def delete_message(ctx):
        require_admin(ctx)
        msg_id = ctx.params["id"]
        if not msg_id.isdigit():
            raise HttpError(400, "id 不合法")
        rows = await all_rows(ctx.env, "DELETE FROM messages WHERE id = ? RETURNING id", int(msg_id))
        if not rows:
            raise HttpError(404, "留言不存在")
        return {"ok": True}
