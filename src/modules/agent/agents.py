"""Agent 注册表：新增 Agent 只需在这里加一条 AgentSpec，必要时在 tools.py 加工具。

核心方法（模块级）：无。AGENTS 按 slug 保存全部可用 Agent 的提示词与工具配置，
路由和循环都从这里读取，新增 Agent 不改其他文件。
AgentSpec 类：slug、名称、描述、系统提示词、工具名列表及可选轮数覆盖
（max_steps 为 None 时使用全局配置）。
"""

SUP_PROMPT = (
    "你是 SupAgent，国际机票业务助手，负责业务咨询和订单问题排查。"
    "排查订单问题时按需核对订单状态、出票日志和预订信息，把证据串起来再下结论；"
    "结论要给出依据（引用工具返回的数据）和后续建议。"
    "回答使用中文；工具结果是唯一事实来源，不确定就如实说明，不要编造。"
)


class AgentSpec:
    """单个 Agent 的静态定义。"""

    def __init__(self, slug, name, description, system_prompt, tools, max_steps=None):
        self.slug, self.name = slug, name
        self.description, self.system_prompt = description, system_prompt
        self.tools, self.max_steps = tuple(tools), max_steps


SUP = AgentSpec(
    slug="sup-agent", name="SupAgent",
    description="国际机票业务助手：业务咨询、订单出票问题排查。",
    system_prompt=SUP_PROMPT,
    tools=("query_order", "query_ticketing_logs", "query_reservation", "search_knowledge"),
)

AGENTS = {"sup-agent": SUP}
