"""问路排程 HTTP 接口：一次请求排出每站所交袋，支持晚到卸货扣袋与规则更新重算。

主前缀 ``/route-plans``；``/ask-routes`` 为同一组能力的语义别名。
所有写操作需要 operator/admin，查询任意登录角色均可。
"""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import Field, model_validator

from core.access import allow
from core.db import transaction
from core.errors import DomainError
from domain.contracts import RequestModel
from domain.route_planner import (
    DEFAULT_STARTED_AT,
    LOCAL_TZ,
    PlannerError,
    plan_route,
)
from domain.route_planner_store import (
    add_unloads,
    list_unloads,
    network_stations,
    replan_payload,
    require_plan,
    save_plan,
)

router = APIRouter(prefix="/route-plans", tags=["Bag route planning"])
alias_router = APIRouter(prefix="/ask-routes", tags=["Ask route alias"])


# ---------------------------------------------------------------------------
# 请求契约
# ---------------------------------------------------------------------------


class BagIn(RequestModel):
    id: str | None = Field(default=None, max_length=64)
    bag_id: str | None = Field(default=None, max_length=64)
    material: str = Field(min_length=1, max_length=32)


class RuleIn(RequestModel):
    effective_at: datetime | None = None
    materials: list[str] = Field(min_length=1, max_length=8)
    opens: int = Field(ge=0, le=1439)
    closes: int = Field(ge=1, le=1440)
    active: bool = True
    intake_score: int = Field(default=0, ge=0, le=100)

    @model_validator(mode="after")
    def _validate_window(self):
        if self.opens >= self.closes:
            raise ValueError("闭点分钟数须大于开放分钟数")
        return self


class StationIn(RequestModel):
    code: str = Field(min_length=1, max_length=32)
    name: str = Field(default="", max_length=80)
    district: str = Field(default="", max_length=80)
    grid_x: int = Field(ge=0, le=99)
    grid_y: int = Field(ge=0, le=99)
    materials: list[str] | None = Field(default=None, max_length=8)
    opens: int | None = Field(default=None, ge=0, le=1439)
    closes: int | None = Field(default=None, ge=1, le=1440)
    active: bool = True
    intake_score: int = Field(default=0, ge=0, le=100)
    effective_at: datetime | None = None
    revisions: list[RuleIn] | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def _require_rules(self):
        if self.revisions:
            return self
        if (
            self.materials is not None
            and self.opens is not None
            and self.closes is not None
        ):
            if self.opens >= self.closes:
                raise ValueError("闭点分钟数须大于开放分钟数")
            return self
        raise ValueError(
            "站点须提供 revisions，或同时提供 materials/opens/closes 单版本规则"
        )


class UnloadIn(RequestModel):
    bag_id: str = Field(min_length=1, max_length=64)
    point_code: str = Field(min_length=1, max_length=32)
    unloaded_at: datetime
    grid_x: int | None = Field(default=None, ge=0, le=99)
    grid_y: int | None = Field(default=None, ge=0, le=99)
    note: str | None = Field(default=None, max_length=200)


class PointIn(RequestModel):
    grid_x: int = Field(ge=0, le=99)
    grid_y: int = Field(ge=0, le=99)


class RoutePlanRequest(RequestModel):
    started_at: datetime | None = None
    event_at: datetime | None = None
    grid_x: int | None = Field(default=None, ge=0, le=99)
    grid_y: int | None = Field(default=None, ge=0, le=99)
    start: PointIn | None = None
    bags: list[BagIn] = Field(min_length=1, max_length=64)
    stations: list[StationIn] | None = Field(default=None, max_length=64)
    use_network: bool = False
    unloads: list[UnloadIn] = Field(default_factory=list, max_length=256)
    rule_updates: list[StationIn] = Field(default_factory=list, max_length=64)
    preference: Literal["distance", "stops"] = "distance"
    persist: bool = True

    @model_validator(mode="after")
    def _require_start(self):
        if self.start is None and self.grid_x is None:
            raise ValueError(
                "须提供 start={grid_x,grid_y} 或顶层 grid_x/grid_y 出发网格"
            )
        return self


class UnloadBatch(RequestModel):
    records: list[UnloadIn] = Field(min_length=1, max_length=256)


class ReplanRequest(RequestModel):
    rule_updates: list[StationIn] = Field(default_factory=list, max_length=64)
    preference: Literal["distance", "stops"] | None = None
    persist: bool = True


# ---------------------------------------------------------------------------
# 组装与执行
# ---------------------------------------------------------------------------


def _payload_from_request(data: RoutePlanRequest) -> dict:
    start = (
        data.start.model_dump()
        if data.start
        else {
            "grid_x": data.grid_x,
            "grid_y": data.grid_y,
        }
    )
    started_at = data.started_at or data.event_at or DEFAULT_STARTED_AT
    return {
        "start": start,
        "started_at": started_at,
        "bags": [bag.model_dump(exclude_none=True) for bag in data.bags],
        "stations": [station.model_dump(exclude_none=True) for station in data.stations]
        if data.stations is not None
        else None,
        "unloads": [record.model_dump(exclude_none=True) for record in data.unloads],
        "rule_updates": [
            update.model_dump(exclude_none=True) for update in data.rule_updates
        ],
        "preference": data.preference,
    }


def _run(payload: dict) -> dict:
    try:
        return dict(plan_route(payload))
    except PlannerError as exc:
        raise DomainError(422, str(exc)) from exc


def _with_id(body: dict, row) -> dict:
    if row is not None:
        body["id"] = row["id"]
        body["route_plan_id"] = row["id"]
        if row.get("created_at") is not None:
            body["created_at"] = row["created_at"].isoformat()
    return body


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


@router.post("", status_code=201)
def create_route_plan(data: RoutePlanRequest, user=Depends(allow("operator", "admin"))):
    payload = _payload_from_request(data)

    # 网络模式或缺省站点时，用数据库中按事件时刻生效的版本装配；
    # 内联站点按 code 覆盖网络快照，便于测试与临时点位。
    needs_db_read = data.use_network or not payload["stations"]
    if needs_db_read:
        at = (
            payload["started_at"]
            if isinstance(payload["started_at"], datetime)
            else datetime.fromisoformat(str(payload["started_at"]))
        )
        with transaction() as conn:
            network = network_stations(
                conn, at.astimezone(LOCAL_TZ) if at.tzinfo else at
            )
        if payload["stations"]:
            merged = {station["code"]: station for station in network}
            for station in payload["stations"]:
                merged[station["code"]] = station
            payload["stations"] = list(merged.values())
        else:
            payload["stations"] = network
        if not payload["stations"]:
            raise DomainError(409, "当前时刻没有可用的回收点规则")

    result = _run(payload)

    if data.persist:
        with transaction() as conn:
            row = save_plan(conn, payload, result, user["id"])
    else:
        row = None
    return _with_id(result, row)


@router.get("/{plan_id}")
def get_route_plan(plan_id: int, _user=Depends(allow())):
    with transaction() as conn:
        row = require_plan(conn, plan_id)
        unloads = list_unloads(conn, plan_id)
    return {
        "id": row["id"],
        "parent_id": row["parent_id"],
        "preference": row["preference"],
        "shortage": row["shortage"],
        "created_at": row["created_at"],
        "request": row["request"],
        "plan": row["result"],
        "unloads": unloads,
    }


@router.post("/{plan_id}/unloads", status_code=201)
def record_route_unloads(
    plan_id: int, data: UnloadBatch, user=Depends(allow("operator", "admin"))
):
    records = [record.model_dump(exclude_none=True) for record in data.records]
    with transaction() as conn:
        require_plan(conn, plan_id)
        saved = add_unloads(conn, plan_id, records)
    return {"plan_id": plan_id, "unloads": saved}


@router.post("/{plan_id}/replan", status_code=201)
def replan_route_plan(
    plan_id: int, data: ReplanRequest, user=Depends(allow("operator", "admin"))
):
    updates = [update.model_dump(exclude_none=True) for update in data.rule_updates]
    with transaction() as conn:
        parent = require_plan(conn, plan_id)
        payload = replan_payload(conn, parent, updates, data.preference)

    result = _run(payload)

    if data.persist:
        with transaction() as conn:
            row = save_plan(conn, payload, result, user["id"], parent_id=plan_id)
    else:
        row = None
    body = _with_id(result, row)
    body["parent_id"] = plan_id
    return body


# 同一能力在 /ask-routes 别名前缀下注册（问路接口的语义命名）。
alias_router.add_api_route("", create_route_plan, methods=["POST"], status_code=201)
alias_router.add_api_route("/{plan_id}", get_route_plan, methods=["GET"])
alias_router.add_api_route(
    "/{plan_id}/unloads", record_route_unloads, methods=["POST"], status_code=201
)
alias_router.add_api_route(
    "/{plan_id}/replan", replan_route_plan, methods=["POST"], status_code=201
)
