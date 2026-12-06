"""问路排程引擎的场景测试与穷举交叉校验。

覆盖任务说明的每一条口径：网格分钟、每袋一次、到达开窗收料、缺袋上报、
Pareto 省路/省停选择、规则更新失效重算、晚到卸货扣袋并从实际最后卸货续排。
"""

import itertools
import random
from datetime import datetime, timedelta

import pytest

from domain.route_planner import (
    LOCAL_TZ,
    RouteSession,
    can_receive,
    manhattan,
    plan_route,
    remaining_plan_still_valid,
)

T0 = "2026-12-06T10:00:00+08:00"


def dt(text):
    return datetime.fromisoformat(text)


def _station(raw):
    from domain.route_planner import coerce_station

    return coerce_station(raw)


# 与 backend/domain/seed.py 一致的演示网络（2026-12-01 生效版本）。
DEMO_STATIONS = [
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
    {
        "code": "NIGHT",
        "name": "夜值互助点",
        "grid_x": 11,
        "grid_y": 11,
        "materials": ["glass"],
        "opens": 1080,
        "closes": 1380,
        "intake_score": 90,
    },
]


def demo_bags():
    return [
        {"id": "glass-bag", "material": "glass"},
        {"id": "paper-bag", "material": "paper"},
        {"id": "fabric-bag", "material": "fabric"},
        {"id": "metal-bag", "material": "metal"},
    ]


def test_basic_grid_minutes_and_assignment():
    plan = plan_route(
        [0, 0],
        [{"id": "g", "material": "glass"}],
        [
            {
                "code": "A",
                "grid_x": 3,
                "grid_y": 4,
                "materials": ["glass"],
                "opens": 0,
                "closes": 1440,
            },
        ],
        started_at=T0,
    )
    assert plan["missing_bags"] == []
    assert plan["stops_count"] == 1
    stop = plan["stops"][0]
    assert stop["point_code"] == "A"
    assert stop["leg_minutes"] == 7  # |3|+|4|
    assert stop["arrival_at"] == "2026-12-06T10:07:00+08:00"
    assert plan["total_distance"] == 7
    assert plan["total_minutes"] == 7
    assert plan["assignments"] == {"g": "A"}
    assert plan["delivered_bags"] == ["g"]


def test_start_at_station_is_zero_leg_first_stop():
    plan = plan_route(
        {"grid_x": 10, "grid_y": 10},
        [{"id": "g", "material": "glass"}],
        DEMO_STATIONS,
        started_at=T0,
    )
    assert plan["stops"][0]["point_code"] in {
        "RIVER",
        "CANAL",
        "RING",
        "DEPOT",
        "NIGHT",
    }
    first = plan["stops"][0]
    # RIVER 与出发格重合；距离最优时第一站行程应为 0 或 1（DEPOT）。
    assert first["leg_minutes"] <= 1
    assert plan["missing_bags"] == []


def test_each_bag_assigned_exactly_once():
    plan = plan_route(
        {"grid_x": 10, "grid_y": 10}, demo_bags(), DEMO_STATIONS, started_at=T0
    )
    assigned = list(plan["assignments"].keys())
    assert sorted(assigned) == ["fabric-bag", "glass-bag", "metal-bag", "paper-bag"]
    # 每袋只出现在一个站的 bags 列表里。
    seen = []
    for stop in plan["stops"]:
        seen.extend(stop["bags"])
    assert sorted(seen) == sorted(plan["delivered_bags"])
    assert len(seen) == len(set(seen))


def test_demo_four_materials_all_delivered_with_optimal_metrics():
    plan = plan_route(
        {"grid_x": 10, "grid_y": 10}, demo_bags(), DEMO_STATIONS, started_at=T0
    )
    assert plan["shortage"] is False
    assert plan["missing_bags"] == []
    # fabric 只能去 CANAL，metal 只能去 RING，paper 只能去 RIVER/DEPOT：至少 3 站。
    assert plan["stops_count"] == 3
    # 距离最优为 9 格（DEPOT→CANAL→RING 或 RIVER→CANAL→RING）。
    assert plan["total_distance"] == 9
    codes = [s["point_code"] for s in plan["stops"]]
    assert "CANAL" in codes and "RING" in codes
    paper_stop = plan["assignments"]["paper-bag"]
    assert paper_stop in {"RIVER", "DEPOT"}
    assert plan["assignments"]["fabric-bag"] == "CANAL"
    assert plan["assignments"]["metal-bag"] == "RING"


def test_arrival_must_be_inside_open_window():
    # 唯一玻璃站 08:00–10:00 开放，10:00 出发走 5 格，10:05 到达已闭窗。
    stations = [
        {
            "code": "LATE",
            "grid_x": 5,
            "grid_y": 0,
            "materials": ["glass"],
            "opens": 480,
            "closes": 600,
        }
    ]
    plan = plan_route(
        {"grid_x": 0, "grid_y": 0},
        [{"id": "g", "material": "glass"}],
        stations,
        started_at=T0,
    )
    assert plan["missing_bags"] == ["g"]
    assert plan["shortage"] is True
    assert plan["missing_reasons"]["g"] == "window_or_rule_unavailable"
    assert plan["stops"] == []


def test_open_window_is_half_open_including_open_excluding_close():
    station = {
        "code": "EDGE",
        "grid_x": 0,
        "grid_y": 0,
        "materials": ["glass"],
        "opens": 600,
        "closes": 660,
    }
    assert (
        can_receive(_station(station), "glass", dt("2026-12-06T10:00:00+08:00")) is True
    )  # 含开启
    assert (
        can_receive(_station(station), "glass", dt("2026-12-06T11:00:00+08:00"))
        is False
    )  # 不含关闭


def test_material_not_accepted_is_reported_missing():
    stations = [
        {
            "code": "A",
            "grid_x": 1,
            "grid_y": 0,
            "materials": ["glass"],
            "opens": 0,
            "closes": 1440,
        }
    ]
    plan = plan_route(
        {"grid_x": 0, "grid_y": 0},
        [{"id": "f", "material": "fabric"}],
        stations,
        started_at=T0,
    )
    assert plan["missing_bags"] == ["f"]
    assert plan["missing_reasons"]["f"] == "no_accepting_station"


def test_inactive_station_cannot_receive():
    stations = [
        {
            "code": "A",
            "grid_x": 0,
            "grid_y": 0,
            "materials": ["glass"],
            "opens": 0,
            "closes": 1440,
            "active": False,
        }
    ]
    plan = plan_route(
        {"grid_x": 0, "grid_y": 0},
        [{"id": "g", "material": "glass"}],
        stations,
        started_at=T0,
    )
    assert plan["missing_bags"] == ["g"]


def test_pareto_tradeoff_distance_default_and_stops_preference():
    stations = [
        {
            "code": "NEAR-A",
            "grid_x": 2,
            "grid_y": 0,
            "materials": ["glass"],
            "opens": 0,
            "closes": 1440,
        },
        {
            "code": "NEAR-B",
            "grid_x": 0,
            "grid_y": 2,
            "materials": ["paper"],
            "opens": 0,
            "closes": 1440,
        },
        {
            "code": "FAR-ALL",
            "grid_x": 10,
            "grid_y": 10,
            "materials": ["glass", "paper"],
            "opens": 0,
            "closes": 1440,
        },
    ]
    bags = [{"id": "g", "material": "glass"}, {"id": "p", "material": "paper"}]

    distance_plan = plan_route(
        {"grid_x": 0, "grid_y": 0}, bags, stations, started_at=T0, preference="distance"
    )
    # 附近分开：2 站 6 格，距离优先推荐。
    assert distance_plan["stops_count"] == 2
    assert distance_plan["total_distance"] == 6
    assert {s["point_code"] for s in distance_plan["stops"]} == {"NEAR-A", "NEAR-B"}

    stops_plan = plan_route(
        {"grid_x": 0, "grid_y": 0}, bags, stations, started_at=T0, preference="stops"
    )
    # 远处一站收齐：1 站 20 格，停站优先推荐。
    assert stops_plan["stops_count"] == 1
    assert stops_plan["total_distance"] == 20
    assert stops_plan["stops"][0]["point_code"] == "FAR-ALL"
    assert set(stops_plan["stops"][0]["bags"]) == {"g", "p"}

    # 两条非支配折衷都在 Pareto 前沿中。
    frontier_pairs = {
        (f["stops_count"], f["total_distance"])
        for f in distance_plan["pareto_frontier"]
    }
    assert (1, 20) in frontier_pairs and (2, 6) in frontier_pairs


def test_dominating_route_wins_under_both_preferences():
    # ONE 站同时接收两料且更近：(1,2) 严格支配分开方案 (2,6) 与远站 (1,20)。
    stations = [
        {
            "code": "NEAR-A",
            "grid_x": 2,
            "grid_y": 0,
            "materials": ["glass"],
            "opens": 0,
            "closes": 1440,
        },
        {
            "code": "NEAR-B",
            "grid_x": 0,
            "grid_y": 2,
            "materials": ["paper"],
            "opens": 0,
            "closes": 1440,
        },
        {
            "code": "ONE",
            "grid_x": 1,
            "grid_y": 1,
            "materials": ["glass", "paper"],
            "opens": 0,
            "closes": 1440,
        },
        {
            "code": "FAR-ALL",
            "grid_x": 10,
            "grid_y": 10,
            "materials": ["glass", "paper"],
            "opens": 0,
            "closes": 1440,
        },
    ]
    bags = [{"id": "g", "material": "glass"}, {"id": "p", "material": "paper"}]
    for pref in ("distance", "stops"):
        plan = plan_route(
            {"grid_x": 0, "grid_y": 0}, bags, stations, started_at=T0, preference=pref
        )
        assert plan["stops_count"] == 1
        assert plan["total_distance"] == 2
        assert plan["stops"][0]["point_code"] == "ONE"


def test_late_unload_records_deduct_bags_and_set_anchor():
    stations = [
        {
            "code": "NEAR-A",
            "grid_x": 2,
            "grid_y": 0,
            "materials": ["glass"],
            "opens": 0,
            "closes": 1440,
        },
        {
            "code": "FAR-ALL",
            "grid_x": 10,
            "grid_y": 10,
            "materials": ["glass", "paper"],
            "opens": 0,
            "closes": 1440,
        },
    ]
    bags = [{"id": "g", "material": "glass"}, {"id": "p", "material": "paper"}]
    # 玻璃袋已在 FAR-ALL 于 10:30 实际卸下（记录晚到也照扣）。
    unloads = [
        {
            "bag_id": "g",
            "point_code": "FAR-ALL",
            "unloaded_at": "2026-12-06T10:30:00+08:00",
        }
    ]
    plan = plan_route(
        {"grid_x": 0, "grid_y": 0}, bags, stations, started_at=T0, unloads=unloads
    )
    assert plan["coverage"]["from_unload_records"] == 1
    assert plan["assignments"]["g"] == "FAR-ALL"
    # 续排锚点是实际最后卸货的 FAR-ALL(10,10) @10:30，剩余 paper 就地交。
    assert plan["anchor"]["source"] == "actual_last_unload"
    assert (plan["anchor"]["grid_x"], plan["anchor"]["grid_y"]) == (10, 10)
    assert plan["anchor"]["at"] == "2026-12-06T10:30:00+08:00"
    assert plan["stops"] == [] or all(
        s["point_code"] != "NEAR-A" for s in plan["stops"]
    )
    assert plan["assignments"]["p"] == "FAR-ALL"
    assert plan["total_distance"] == 0
    assert plan["missing_bags"] == []


def test_late_records_out_of_order_use_latest_actual_unload():
    stations = [
        {
            "code": "A",
            "grid_x": 1,
            "grid_y": 0,
            "materials": ["glass", "paper"],
            "opens": 0,
            "closes": 1440,
        },
        {
            "code": "B",
            "grid_x": 5,
            "grid_y": 5,
            "materials": ["glass", "paper"],
            "opens": 0,
            "closes": 1440,
        },
    ]
    bags = [{"id": "g", "material": "glass"}, {"id": "p", "material": "paper"}]
    # 两条记录乱序到达：最晚实际卸货在 B @11:00。
    unloads = [
        {"bag_id": "p", "point_code": "A", "unloaded_at": "2026-12-06T10:20:00+08:00"},
        {"bag_id": "g", "point_code": "B", "unloaded_at": "2026-12-06T11:00:00+08:00"},
    ]
    plan = plan_route(
        {"grid_x": 0, "grid_y": 0}, bags, stations, started_at=T0, unloads=unloads
    )
    assert plan["anchor"]["point_code"] == "B"
    assert plan["anchor"]["at"] == "2026-12-06T11:00:00+08:00"
    assert plan["missing_bags"] == [] and plan["stops"] == []


def test_rule_update_invalidates_remainder_and_replans_from_actual_unload():
    stations = [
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
    ]
    bags = [{"id": "g", "material": "glass"}, {"id": "p", "material": "paper"}]

    session = RouteSession({"grid_x": 0, "grid_y": 0}, bags, stations, started_at=T0)
    initial = session.initial_plan()
    assert [s["point_code"] for s in initial["stops"]] == ["A", "B"]

    # 玻璃袋已在 A 实际卸下（10:02）；10:03 收到 B 的规则更新：不再收 paper。
    session.record_unload("g", "A", "2026-12-06T10:02:00+08:00")
    session.update_rules(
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
    )
    updated_table = [dict(s) for s in stations]
    updated_table[1] = {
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
    # 原余程第二站 B 在 10:06 到达时新规则已不收 paper → 失效。
    assert remaining_plan_still_valid(initial, updated_table) is False

    replanned = session.replan()
    assert replanned["coverage"]["from_unload_records"] == 1
    assert replanned["anchor"]["point_code"] == "A"
    assert replanned["anchor"]["at"] == "2026-12-06T10:02:00+08:00"
    # 剩余 paper 只能改走 C（B 新规则不收 paper）。
    assert replanned["stops_count"] == 1
    assert replanned["stops"][0]["point_code"] == "C"
    assert replanned["stops"][0]["bags"] == ["p"]
    # A(2,0) → C(10,10) = 18 格，10:02 出发 10:20 到达。
    assert replanned["total_distance"] == 18
    assert replanned["stops"][0]["arrival_at"] == "2026-12-06T10:20:00+08:00"
    assert replanned["missing_bags"] == []


def test_rule_version_effective_time_selects_correct_rule():
    station = {
        "code": "R",
        "grid_x": 0,
        "grid_y": 0,
        "revisions": [
            {
                "effective_at": "2026-12-01T00:00:00+08:00",
                "materials": ["glass"],
                "opens": 480,
                "closes": 1080,
                "active": True,
            },
            {
                "effective_at": "2026-12-06T09:30:00+08:00",
                "materials": ["paper"],
                "opens": 480,
                "closes": 960,
                "active": True,
            },
        ],
    }
    # 09:00 时只有旧版（玻璃，窗口到 18:00）。
    assert can_receive(_station(station), "glass", dt("2026-12-06T09:00:00+08:00"))
    assert not can_receive(_station(station), "paper", dt("2026-12-06T09:00:00+08:00"))
    # 10:00 时新版生效（只收纸，16:00 关）。
    assert can_receive(_station(station), "paper", dt("2026-12-06T10:00:00+08:00"))
    assert not can_receive(_station(station), "glass", dt("2026-12-06T10:00:00+08:00"))
    # 16:30 新版窗口已关。
    assert not can_receive(_station(station), "paper", dt("2026-12-06T16:30:00+08:00"))


def test_output_is_json_serializable_and_dict_and_attr_accessible():
    import json

    plan = plan_route(
        {"grid_x": 0, "grid_y": 0},
        ["glass", "paper"],
        [
            {
                "code": "A",
                "grid_x": 1,
                "grid_y": 0,
                "materials": ["glass", "paper"],
                "opens": 0,
                "closes": 1440,
            },
        ],
        started_at=T0,
    )
    text = json.dumps(plan, ensure_ascii=False)
    again = json.loads(text)
    assert again["total_distance"] == plan["total_distance"] == 1
    assert plan.stops[0].point_code == "A"
    assert plan.total_distance == 1


def test_deterministic_across_calls():
    kwargs = dict(
        start={"grid_x": 10, "grid_y": 10},
        bags=demo_bags(),
        stations=DEMO_STATIONS,
        started_at=T0,
    )
    first = plan_route(**kwargs)
    second = plan_route(**kwargs)
    assert dict(first) == dict(second)


def test_accepts_positional_and_payload_dict_forms():
    stations = [
        {
            "code": "A",
            "grid_x": 1,
            "grid_y": 1,
            "materials": ["glass"],
            "opens": 0,
            "closes": 1440,
        }
    ]
    positional = plan_route(
        (0, 0), [{"id": "g", "material": "glass"}], stations, started_at=T0
    )
    payload = plan_route(
        {
            "start": (0, 0),
            "bags": [{"id": "g", "material": "glass"}],
            "stations": stations,
            "started_at": T0,
        }
    )
    assert positional["total_distance"] == payload["total_distance"] == 2
    assert positional["stops"][0]["point_code"] == "A"


# ---------------------------------------------------------------------------
# 穷举交叉校验：用独立的 itertools 枚举实现核对最优覆盖与 (D,K) 选择
# ---------------------------------------------------------------------------


def _brute_optimal(start_xy, bags, station_rows, t0):
    """独立穷举：所有“每个停靠站都实际交袋”的站点有序序列。

    对固定序列按到站顺序把每个袋派给第一个可行站（贪心可证明不劣于任意
    子集分配），返回全局最高覆盖下的字典序最优 key=(distance, stops, codes)。
    """
    stations = [_station(s) for s in station_rows]
    best_coverage = -1
    best_key = None
    n = len(stations)
    for k in range(0, n + 1):
        for seq in itertools.permutations(stations, k):
            pos = start_xy
            at = t0
            dist = 0
            assigned: set[str] = set()
            used_codes: list[str] = []
            for st in seq:
                leg = manhattan(pos, (st.x, st.y))
                at = at + timedelta(minutes=leg)
                dist += leg
                taken = []
                for bag in bags:
                    if bag["id"] not in assigned and can_receive(
                        st, bag["material"], at
                    ):
                        assigned.add(bag["id"])
                        taken.append(bag["id"])
                if taken:
                    used_codes.append(st.code)
                pos = (st.x, st.y)
            # 只承认每个序列站都真正交袋的干净路线；含空停的路线等价于
            # 去掉空停后的更短序列，已在其它排列中枚举。
            if len(used_codes) != k:
                continue
            key = (dist, len(used_codes), tuple(used_codes))
            if len(assigned) > best_coverage or (
                len(assigned) == best_coverage and (best_key is None or key < best_key)
            ):
                best_coverage = len(assigned)
                best_key = key
    return best_coverage, best_key


@pytest.mark.parametrize("seed", range(200))
def test_random_instances_match_brute_force(seed):
    rng = random.Random(seed)
    s_count = rng.randint(1, 4)
    b_count = rng.randint(1, 4)
    materials = ["glass", "paper", "fabric", "metal"]
    station_rows = []
    for i in range(s_count):
        opens = rng.choice([0, 300, 420, 480, 540, 600, 1080])
        closes = min(1440, opens + rng.choice([60, 120, 240, 480, 720]))
        if closes <= opens:
            closes = min(1440, opens + 60)
        station_rows.append(
            {
                "code": f"S{i}",
                "grid_x": rng.randint(0, 8),
                "grid_y": rng.randint(0, 8),
                "materials": rng.sample(materials, rng.randint(1, 3)),
                "opens": opens,
                "closes": closes,
                "active": rng.random() > 0.1,
            }
        )
    bags = [{"id": f"b{i}", "material": rng.choice(materials)} for i in range(b_count)]
    start_xy = (rng.randint(0, 8), rng.randint(0, 8))
    hour = rng.randint(7, 12)
    t0 = datetime(2026, 12, 6, hour, rng.choice([0, 5, 15, 30]), tzinfo=LOCAL_TZ)

    plan = plan_route(
        {"grid_x": start_xy[0], "grid_y": start_xy[1]},
        bags,
        station_rows,
        started_at=t0,
    )

    # 1) 推荐路线自身必须可行：逐站复核时刻与物料。
    at = t0
    pos = start_xy
    table = {s["code"]: _station(s) for s in station_rows}
    for stop in plan["stops"]:
        leg = manhattan(pos, (stop["grid_x"], stop["grid_y"]))
        at = at + timedelta(minutes=leg)
        assert stop["leg_minutes"] == leg
        assert stop["arrival_at"] == at.isoformat()
        station = table[stop["point_code"]]
        for bid in stop["bags"]:
            assert can_receive(station, stop["materials"][bid], at)
        pos = (stop["grid_x"], stop["grid_y"])

    # 2) 覆盖数与穷举最优一致。
    brute_cov, brute_key = _brute_optimal(start_xy, bags, station_rows, t0)
    assert plan["coverage"]["delivered"] == brute_cov

    # 3) 距离优先推荐的 (D,K) 与穷举字典序最优一致（同 key 下编码顺序也一致）。
    actual_key = (
        plan["total_distance"],
        plan["stops_count"],
        tuple(s["point_code"] for s in plan["stops"]),
    )
    assert actual_key == brute_key, (seed, actual_key, brute_key)

    # 4) 前沿中任一方案的 (停站, 路程) 都不被前沿内其它方案严格占优。
    pool_pairs = [
        (f["stops_count"], f["total_distance"]) for f in plan["pareto_frontier"]
    ]
    for i, a in enumerate(pool_pairs):
        for j, b in enumerate(pool_pairs):
            if i == j:
                continue
            assert not (
                b[0] <= a[0] and b[1] <= a[1] and (b[0] < a[0] or b[1] < a[1])
            ), (seed, a, b)
    assert plan["missing_bags"] == [
        b["id"] for b in bags if b["id"] not in plan["assignments"]
    ]
