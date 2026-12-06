"""问路排程 HTTP 层测试：直接调用路由处理函数 + 假连接，无需 Postgres/httpx。

同时校验应用装配后 /route-plans 与别名 /ask-routes 均已注册。
"""

from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from domain import route_planner_routes as rp_routes
from domain.route_planner_routes import (
    ReplanRequest,
    RoutePlanRequest,
    UnloadBatch,
)

USER = {"id": 7, "username": "operator", "role": "operator"}
T0 = "2026-12-06T10:00:00+08:00"

STATIONS = [
    {
        "code": "RIVER",
        "name": "河埠分类角",
        "grid_x": 10,
        "grid_y": 10,
        "materials": ["glass", "paper"],
        "opens": 480,
        "closes": 1080,
        "intake_score": 81,
    },
    {
        "code": "CANAL",
        "name": "运河再生亭",
        "grid_x": 12,
        "grid_y": 12,
        "materials": ["glass", "fabric"],
        "opens": 540,
        "closes": 1140,
        "intake_score": 64,
    },
    {
        "code": "RING",
        "name": "环桥代收站",
        "grid_x": 15,
        "grid_y": 14,
        "materials": ["glass", "metal"],
        "opens": 480,
        "closes": 960,
        "intake_score": 73,
    },
    {
        "code": "DEPOT",
        "name": "东库纸品站",
        "grid_x": 11,
        "grid_y": 10,
        "materials": ["paper"],
        "opens": 480,
        "closes": 1140,
        "intake_score": 60,
    },
]

BAGS = [
    {"id": "g", "material": "glass"},
    {"id": "p", "material": "paper"},
    {"id": "f", "material": "fabric"},
    {"id": "m", "material": "metal"},
]


class FakeResult:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = rows or []

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class FakeConn:
    """记录 SQL 意图并按语句类型返回脚本化结果的最小连接。"""

    def __init__(self, plan_row=None, unload_rows=None):
        self.plan_row = plan_row
        self.unload_rows = unload_rows or []
        self.inserts = []

    def execute(self, sql, params=None):
        head = sql.lstrip().lower()
        if head.startswith("insert into route_plans"):
            self.inserts.append(("plan", params))
            return FakeResult(
                {
                    "id": 101,
                    "parent_id": params[1] if params else None,
                    "created_at": datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc),
                }
            )
        if head.startswith("insert into route_unloads"):
            self.inserts.append(("unload", params))
            return FakeResult(
                {
                    "id": 1,
                    "plan_id": params[0],
                    "bag_id": params[1],
                    "point_code": params[2],
                    "unloaded_at": params[3],
                    "note": params[4],
                    "recorded_at": datetime(2026, 12, 6, 10, 5, tzinfo=timezone.utc),
                }
            )
        if "from route_unloads" in head:
            return FakeResult(rows=list(self.unload_rows))
        if "from route_plans" in head:
            if self.plan_row is None:
                return FakeResult(None)
            return FakeResult(self.plan_row)
        return FakeResult({})


@pytest.fixture
def fake_db(monkeypatch):
    conn_holder = {}

    @contextmanager
    def fake_transaction():
        conn = FakeConn(
            plan_row=conn_holder.get("plan_row"),
            unload_rows=conn_holder.get("unload_rows") or [],
        )
        conn_holder["conn"] = conn
        yield conn

    monkeypatch.setattr(rp_routes, "transaction", fake_transaction)
    return conn_holder


def _request(**overrides):
    data = {
        "started_at": T0,
        "grid_x": 10,
        "grid_y": 10,
        "bags": BAGS,
        "stations": STATIONS,
        "preference": "distance",
    }
    data.update(overrides)
    return RoutePlanRequest(**data)


def test_create_plan_handler_returns_plan_and_persists(fake_db):
    body = rp_routes.create_route_plan(_request(), USER)
    assert body["id"] == 101
    assert body["route_plan_id"] == 101
    assert body["shortage"] is False
    assert body["stops_count"] == 3
    assert body["total_distance"] == 9
    assert {s["point_code"] for s in body["stops"]} == {"DEPOT", "CANAL", "RING"}
    # 持久化了请求快照与结果（Jsonb 适配在真实 psycopg 下生效）。
    conn = fake_db["conn"]
    assert any(kind == "plan" for kind, _ in conn.inserts)


def test_create_plan_without_persist_skips_db_write(monkeypatch):
    calls = {"n": 0}

    @contextmanager
    def boom():
        calls["n"] += 1
        raise AssertionError("persist=False 且内联站点不应访问数据库")
        yield  # pragma: no cover

    monkeypatch.setattr(rp_routes, "transaction", boom)
    body = rp_routes.create_route_plan(_request(persist=False), USER)
    assert body["stops_count"] == 3
    assert "id" not in body
    assert calls["n"] == 0


def test_request_requires_start_and_bags():
    with pytest.raises(ValidationError):
        RoutePlanRequest(started_at=T0, bags=BAGS, stations=STATIONS)  # 无出发网格
    with pytest.raises(ValidationError):
        RoutePlanRequest(
            started_at=T0, grid_x=10, grid_y=10, bags=[], stations=STATIONS
        )
    with pytest.raises(ValidationError):
        RoutePlanRequest(
            started_at=T0,
            grid_x=10,
            grid_y=10,
            bags=BAGS,
            stations=[{**STATIONS[0], "opens": 600, "closes": 480}],
        )


def test_get_plan_handler(fake_db):
    fake_db["plan_row"] = {
        "id": 101,
        "parent_id": None,
        "preference": "distance",
        "shortage": False,
        "created_at": datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc),
        "request": {"started_at": T0},
        "result": {"stops_count": 3},
    }
    out = rp_routes.get_route_plan(101, USER)
    assert out["id"] == 101
    assert out["plan"] == {"stops_count": 3}
    assert out["unloads"] == []


def test_record_unloads_handler(fake_db):
    fake_db["plan_row"] = {"id": 101}
    batch = UnloadBatch(
        records=[
            {
                "bag_id": "g",
                "point_code": "RIVER",
                "unloaded_at": T0,
                "note": "现场卸袋",
            }
        ]
    )
    out = rp_routes.record_route_unloads(101, batch, USER)
    assert out["plan_id"] == 101
    assert out["unloads"][0]["bag_id"] == "g"
    assert out["unloads"][0]["point_code"] == "RIVER"


def test_replan_handler_uses_stored_unloads_and_updates(fake_db):
    # 原请求快照：玻璃+纸两袋，A 近、B 近纸、C 远全收。
    original_payload = {
        "start": {"grid_x": 0, "grid_y": 0},
        "started_at": T0,
        "bags": [{"id": "g", "material": "glass"}, {"id": "p", "material": "paper"}],
        "stations": [
            {
                "code": "A",
                "grid_x": 2,
                "grid_y": 0,
                "materials": ["glass"],
                "opens": 0,
                "closes": 1440,
            },
            {
                "code": "B",
                "grid_x": 0,
                "grid_y": 2,
                "materials": ["paper"],
                "opens": 0,
                "closes": 1440,
            },
            {
                "code": "C",
                "grid_x": 10,
                "grid_y": 10,
                "materials": ["glass", "paper"],
                "opens": 0,
                "closes": 1440,
            },
        ],
        "preference": "distance",
    }
    fake_db["plan_row"] = {
        "id": 101,
        "parent_id": None,
        "preference": "distance",
        "request": original_payload,
        "result": {},
    }
    fake_db["unload_rows"] = [
        {
            "id": 1,
            "plan_id": 101,
            "bag_id": "g",
            "point_code": "A",
            "unloaded_at": datetime(
                2026, 12, 6, 2, 2, tzinfo=timezone.utc
            ),  # 10:02 +08
            "note": None,
            "recorded_at": None,
        }
    ]
    req = ReplanRequest(
        rule_updates=[
            {
                "code": "B",
                "grid_x": 0,
                "grid_y": 2,
                "revisions": [
                    {
                        "effective_at": "2026-12-06T10:03:00+08:00",
                        "materials": ["glass"],
                        "opens": 0,
                        "closes": 1440,
                        "active": True,
                    }
                ],
            }
        ]
    )
    body = rp_routes.replan_route_plan(101, req, USER)
    assert body["parent_id"] == 101
    assert body["coverage"]["from_unload_records"] == 1
    assert body["anchor"]["point_code"] == "A"
    assert body["stops_count"] == 1
    assert body["stops"][0]["point_code"] == "C"
    assert body["missing_bags"] == []
    assert body["id"] == 101


def test_app_registers_planner_routes():
    import main

    paths = {route.path for route in main.app.routes}
    assert "/route-plans" in paths
    assert "/route-plans/{plan_id}" in paths
    assert "/route-plans/{plan_id}/unloads" in paths
    assert "/route-plans/{plan_id}/replan" in paths
    assert "/ask-routes" in paths
    assert "/ask-routes/{plan_id}/replan" in paths
