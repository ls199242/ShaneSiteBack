"""Agent 模块的路由注册出口，供 Worker 入口统一加载。

核心接口（模块级）：register（从 routes 导出）将 Agent 列表与问答接口注册到
路由器；本文件不定义方法，也不直接访问数据库或模型服务。
"""
from .routes import register

__all__ = ["register"]
