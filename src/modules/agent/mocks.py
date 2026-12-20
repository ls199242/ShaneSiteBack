"""供应商 Agent 的内存 mock 数据：订单、出票日志与预订信息。

数据纯内存只读，001 复刻首页"国际机票 · 出票失败排查"演示场景
（支付与发起出票均晚于 10:15:00 的出票时限），002 为正常出票对照。
工具经 lookup_* 取格式化文本，未知订单或缺失订单号返回明确提示；
后续接入真实供应商系统时只需替换本模块实现。
"""
MOCK_ORDERS = {
    "001": {
        "order": "订单 001 · 国际机票\n已支付 · 支付时间 10:18:06",
        "ticketing_logs": "10:18:09 发起出票 · 失败\nTICKETING_TIME_LIMIT_EXPIRED",
        "reservation": "出票时限 10:15:00\n预订有效性、舱位及票价需重新核实",
    },
    "002": {
        "order": "订单 002 · 国际机票\n已支付 · 支付时间 09:00:31",
        "ticketing_logs": "09:00:35 发起出票 · 成功\n票号 999-2100-002",
        "reservation": "出票时限 10:30:00\n预订有效 · 舱位 Y · 票价已锁定",
    },
}


def _lookup(order_id, field):
    """按订单号取指定视图文本；订单号缺失或未知返回提示文本。"""
    if order_id is None or not str(order_id).strip():
        return "缺少订单号"
    key = str(order_id).strip()
    order = MOCK_ORDERS.get(key)
    if order is None:
        return f"订单不存在：{key}"
    return order[field]


def lookup_order(order_id):
    """订单基本信息：产品、支付状态与支付时间。"""
    return _lookup(order_id, "order")


def lookup_ticketing_logs(order_id):
    """出票日志：发起时间、结果、失败错误码或票号。"""
    return _lookup(order_id, "ticketing_logs")


def lookup_reservation(order_id):
    """预订信息：出票时限与预订有效性。"""
    return _lookup(order_id, "reservation")
