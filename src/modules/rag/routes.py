"""注册 RAG HTTP 接口，处理请求体边界、管理员鉴权和业务限流。

核心方法（模块级）：read_json 及其内部 collect 有界读取 JSON 对象；limited 创建
服务并消耗配额；public_document 筛选公开文档字段。
register 注册公开问答、文档列表/详情及检索，以及受管理员鉴权保护的管理接口。
管理员鉴权先于管理接口操作；chat/search 在读取正文前扣配额，失败不退回。
导入与删除受理后由执行上下文在响应后继续向量操作，接口本身快速返回。
"""
import asyncio
import json

from core.auth import require_admin
from core.http import HttpError
from .config import MAX_BODY_BYTES
from .service import build_service


PUBLIC_DOCUMENT_FIELDS = ("id", "title", "char_count", "chunk_count", "status", "created_at", "updated_at")


def public_document(document):
    """仅返回公开文档字段。"""
    return {field: document[field] for field in PUBLIC_DOCUMENT_FIELDS}


async def read_json(ctx):
    """从上下文请求流读取至多 MAX_BODY_BYTES 字节，返回 UTF-8 JSON 对象。

    同时检查声明长度和实际字节数，伪造/缺失 Content-Length 不绕过上限；正文缺失、
    非法长度或 JSON 抛 400，超限抛 413。读取超时 10 秒取消流并抛 408，始终释放 reader 锁。
    """
    declared = ctx.header("Content-Length")
    if declared:
        try:
            length = int(declared)
            if length < 0:
                raise ValueError()
        except ValueError:
            raise HttpError(400, "Content-Length 不合法") from None
        if length > MAX_BODY_BYTES:
            raise HttpError(413, "请求正文过大")
    body = getattr(ctx.request, "body", None)
    if body is None:
        raise HttpError(400, "请求正文为空")
    reader = body.getReader()

    async def collect():
        """逐段累计实际字节并解析对象，超限主动取消 reader；无效编码或非对象 JSON 抛 400。"""
        data = bytearray()
        while True:
            part = await reader.read()
            done = part.get("done") if isinstance(part, dict) else part.done
            if done:
                break
            value = part.get("value") if isinstance(part, dict) else part.value
            size = len(value) if isinstance(value, (bytes, bytearray, memoryview)) else int(value.byteLength)
            if len(data) + size > MAX_BODY_BYTES:
                await reader.cancel()
                raise HttpError(413, "请求正文过大")
            data.extend(value.to_py() if hasattr(value, "to_py") else value)
        try:
            result = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise HttpError(400, "请求格式不正确") from None
        if not isinstance(result, dict):
            raise HttpError(400, "请求格式不正确")
        return result

    try:
        return await asyncio.wait_for(collect(), timeout=10)
    except asyncio.TimeoutError:
        await reader.cancel()
        raise HttpError(408, "读取请求正文超时") from None
    finally:
        reader.releaseLock()


async def limited(ctx, scope):
    """创建服务并扣指定 scope 的 IP 分钟/全站日配额，成功返回服务；缺 IP 归入 unknown。"""
    service = build_service(ctx.env)
    await service.limit(scope, ctx.header("CF-Connecting-IP") or "unknown", ctx.var("IP_SALT"))
    return service


def register(r):
    """向传入路由器注册 RAG handler，无返回值；注册时不访问模型或数据库。"""
    @r.post("/api/rag/chat")
    async def chat(ctx):
        """公开问答：先扣 chat 配额，再读取 question 并返回回答/来源，错误交入口统一处理。"""
        service = await limited(ctx, "chat")
        body = await read_json(ctx)
        return await service.answer(body.get("question"))

    @r.get("/api/rag/docs")
    async def public_list_docs(ctx):
        """公开文档摘要和容量统计，按白名单筛选字段，只包含 docs/used_chunks/max_chunks。"""
        result = await build_service(ctx.env).list_docs()
        return {
            "docs": [public_document(document) for document in result["docs"]],
            "used_chunks": result["used_chunks"],
            "max_chunks": result["max_chunks"],
        }

    @r.get("/api/rag/docs/{id}")
    async def public_get_doc(ctx):
        """公开文档摘要及切片，不返回管理状态细节，也不推进同步。"""
        document = await build_service(ctx.env).get_doc(ctx.params["id"])
        return {**public_document(document), "chunks": document["chunks"]}

    @r.post("/api/rag/search")
    async def public_search(ctx):
        """公开试检索：先扣 search 配额，再读取 query 并返回 matches。"""
        service = await limited(ctx, "search")
        body = await read_json(ctx)
        return {"matches": await service.search(body.get("query"))}

    @r.get("/api/rag/admin/docs")
    async def list_docs(ctx):
        """管理员鉴权后返回所有文档摘要及容量统计，此接口不消耗 RAG 配额。"""
        require_admin(ctx)
        return await build_service(ctx.env).list_docs()

    @r.post("/api/rag/admin/docs")
    async def create_doc(ctx):
        """管理员鉴权后读取标题/正文导入：先落 D1，再后台写入向量，固定返回 202。"""
        require_admin(ctx)
        body = await read_json(ctx)
        return await build_service(ctx.env).ingest(
            body.get("title"), body.get("text"), ctx.wait_until), 202

    @r.get("/api/rag/admin/docs/{id}")
    async def get_doc(ctx):
        """管理员鉴权后按路径 ID 返回含原文切片的详情；非法 ID 或缺失文档由服务层报错。"""
        require_admin(ctx)
        return await build_service(ctx.env).get_doc(ctx.params["id"])

    @r.post("/api/rag/admin/docs/{id}/sync")
    async def sync_doc(ctx):
        """管理员手动执行一次向量状态确认，无后台轮询或自动重试。"""
        require_admin(ctx)
        return await build_service(ctx.env).sync(ctx.params["id"])

    @r.delete("/api/rag/admin/docs/{id}")
    async def delete_doc(ctx):
        """先置 deleting 重置计时，再后台提交向量删除；再次调用即重试删除。"""
        require_admin(ctx)
        return await build_service(ctx.env).delete(ctx.params["id"], ctx.wait_until), 202

    @r.post("/api/rag/admin/search")
    async def search(ctx):
        """管理员鉴权并扣 search 配额后读取 query，返回含原文的 matches，不调用回答生成。"""
        require_admin(ctx)
        service = await limited(ctx, "search")
        body = await read_json(ctx)
        return {"matches": await service.search(body.get("query"))}
