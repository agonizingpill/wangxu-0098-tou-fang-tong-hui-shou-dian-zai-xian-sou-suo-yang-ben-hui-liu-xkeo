"""问路排程引擎的兼容入口：``domain.bag_routing``。

规范实现位于 :mod:`domain.route_planner`，本模块仅重新导出公开 API，
便于按“袋料路由”命名习惯导入。
"""

from domain.route_planner import (
    AttrDict,
    Bag,
    PlannerError,
    RouteSession,
    Station,
    UnloadRecord,
    RuleVersion,
    as_datetime,
    can_receive,
    coerce_bags,
    coerce_stations,
    manhattan,
    merge_rule_updates,
    minute_of_day,
    plan_bag_route,
    plan_delivery,
    plan_route,
    plan_route_json,
    plan_routes,
    remaining_plan_still_valid,
    replan_route,
    ask_route,
    solve_route,
)

__all__ = [
    "AttrDict",
    "Bag",
    "PlannerError",
    "RouteSession",
    "Station",
    "UnloadRecord",
    "RuleVersion",
    "as_datetime",
    "can_receive",
    "coerce_bags",
    "coerce_stations",
    "manhattan",
    "merge_rule_updates",
    "minute_of_day",
    "plan_bag_route",
    "plan_delivery",
    "plan_route",
    "plan_route_json",
    "plan_routes",
    "remaining_plan_still_valid",
    "replan_route",
    "ask_route",
    "solve_route",
]
