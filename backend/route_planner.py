"""顶层兼容入口：实现位于 ``domain.route_planner``。

当测试或脚本把 ``backend/`` 放入 ``sys.path`` 后直接 ``import route_planner``
时，由此模块重新导出引擎公开 API。
"""

from domain.route_planner import *  # noqa: F401,F403
from domain.route_planner import (  # noqa: F401
    AttrDict,
    Bag,
    PlannerError,
    RouteSession,
    Station,
    UnloadRecord,
    RuleVersion,
    plan_route,
    plan_routes,
    plan_delivery,
    plan_bag_route,
    ask_route,
    solve_route,
    replan_route,
    remaining_plan_still_valid,
)
