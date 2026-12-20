"""Agent 的 SSE 流式响应封装：基于 IdentityTransformStream 逐事件推送。

核心方法（模块级）：无。SseWriter 创建时建立双向流，writable 侧由后台任务经
send 写入 "data: {json}\\n\\n" 帧，readable 侧作为 workers.Response 的 body 返回；
写失败（客户端断开）后置 closed 并静默丢弃后续事件。
工厂参数 create_stream 供测试注入替身，缺省懒加载 Worker 运行时的 JS 类。
"""
import json


class SseWriter:
    """一次流式响应的写入器；不持有业务状态，事件内容由调用方决定。"""

    def __init__(self, create_stream=None):
        if create_stream is None:
            from js import IdentityTransformStream, TextEncoder

            def create_stream():
                return IdentityTransformStream.new(), TextEncoder.new()
        stream, self._encoder = create_stream()
        self._writer = stream.writable.getWriter()
        self.readable = stream.readable
        self.closed = False

    async def send(self, event):
        """写入一个 SSE 事件帧；客户端断开后置 closed 并静默返回。"""
        if self.closed:
            return
        data = "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
        try:
            await self._writer.write(self._encoder.encode(data))
        except Exception:
            self.closed = True

    async def close(self):
        """关闭写端结束响应；重复调用与失败静默处理。"""
        if self.closed:
            return
        self.closed = True
        try:
            await self._writer.close()
        except Exception:
            pass

    def response(self, cors=None):
        """以 readable 为 body 构造带 CORS 与 SSE 头的响应。"""
        from workers import Response
        headers = {"Content-Type": "text/event-stream; charset=utf-8",
                   "Cache-Control": "no-store"}
        headers.update(cors or {})
        return Response(self.readable, headers=headers)
