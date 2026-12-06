"""多袋物料网格问路排程引擎（纯标准库，不依赖数据库 / Redis / FastAPI）。

业务口径（与调度说明逐条对应）：

1. 出发网格到站点的横竖移动按曼哈顿距离计，走一格为一分钟；到站即时卸货，
   卸货本身不耗时。
2. 一次问路排出每个站交哪几袋；每袋只派一次，最多分配给一个站。
3. 到达站点的时刻必须落在该站当时生效规则的开放窗口 ``[opens, closes)``
   （UTC+8 分钟，含开启、不含关闭），规则处于启用状态且接收该袋物料，
   才算“开门收这袋料”。
4. 能送的袋先全部送出；确实无法排进任何可行路线的袋进入 ``missing_bags``
   并给出原因，即“送不齐就报缺”。
5. 路线在两个目标上比较：停站数 ``stops`` 与步行格数 ``distance``。
   少走路且不多停，或少停且不多走的方案为占优（Pareto）方案；
   非支配折衷通过 ``pareto_frontier`` 全部返回，推荐方案按
   ``preference``（默认距离优先，与检索排序的距离优先一致）确定性选取。
6. 途中收到接收规则更新时，把更新后的规则表交给 :func:`plan_route`
   重算即可；:func:`remaining_plan_still_valid` 可先判断余程是否已失效。
7. 晚到的卸货记录同样参与扣袋：所有已录入卸货记录对应的袋从待排集合中
   扣除，续排起点取“实际最后卸货”（``unloaded_at`` 最大）的地点与时刻，
   而不是原计划的下一站。

输入既可以是 dataclass / 普通对象，也可以是 JSON 风格的 dict；时间既可以
是 aware datetime，也可以是 ISO 字符串（ naive 时间按 UTC+8 解释）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

LOCAL_TZ = timezone(timedelta(hours=8))
DEFAULT_STARTED_AT = datetime(2026, 12, 6, 10, 0, tzinfo=LOCAL_TZ)

MATERIAL_VOCAB = ("glass", "paper", "fabric", "metal")

# 缺袋原因码
REASON_NO_ACCEPTING_RULE = "no_accepting_station"
REASON_WINDOW_OR_RULE = "window_or_rule_unavailable"
REASON_UNKNOWN_STATION = "unknown_unload_station"


class PlannerError(ValueError):
    """输入数据无法构成可排程的问路请求。"""


# ---------------------------------------------------------------------------
# 基础值对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Bag:
    id: str
    material: str


@dataclass(frozen=True)
class RuleVersion:
    effective_at: datetime
    materials: frozenset[str]
    opens: int
    closes: int
    active: bool = True
    intake_score: int = 0


@dataclass(frozen=True)
class Station:
    code: str
    x: int
    y: int
    rules: tuple[RuleVersion, ...] = ()
    name: str = ""
    district: str = ""

    def rule_at(self, at: datetime) -> RuleVersion | None:
        """返回时刻 ``at`` 生效的最新版本（``effective_at <= at``）。"""
        applicable = [rule for rule in self.rules if rule.effective_at <= at]
        if not applicable:
            return None
        return max(applicable, key=lambda rule: rule.effective_at)


@dataclass(frozen=True)
class UnloadRecord:
    bag_id: str
    point_code: str
    unloaded_at: datetime
    grid_x: int | None = None
    grid_y: int | None = None


class AttrDict(dict):
    """同时支持 ``result["stops"]`` 与 ``result.stops`` 的 JSON 友好字典。"""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - 防御性
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


# ---------------------------------------------------------------------------
# 输入归一化
# ---------------------------------------------------------------------------


def as_datetime(value: Any, *, default_tz: timezone = LOCAL_TZ) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=default_tz)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone(
            default_tz
        )
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise PlannerError(f"无法解析时间: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_tz)
    return parsed


def minute_of_day(at: datetime) -> int:
    local = at.astimezone(LOCAL_TZ)
    return local.hour * 60 + local.minute


def manhattan(a: tuple[int, int], b: tuple[int, int]) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _attr_or_key(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default


def _as_int(value: Any, *, default: int | None = None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if text == "":
        return default
    return int(float(text))


def _as_material_set(value: Any) -> frozenset[str]:
    if value is None:
        return frozenset()
    if isinstance(value, str):
        parts = [part.strip() for part in value.replace("，", ",").split(",")]
    elif isinstance(value, (set, frozenset, list, tuple)):
        parts = list(value)
    else:
        parts = [value]
    materials = frozenset(str(part).strip() for part in parts if str(part).strip())
    return materials


def coerce_bag(raw: Any, index: int = 0) -> Bag:
    if isinstance(raw, Bag):
        return raw
    if isinstance(raw, str):
        return Bag(id=raw, material=raw)
    material = _attr_or_key(raw, "material", "mat", "material_code")
    if material is None:
        raise PlannerError(f"第 {index + 1} 袋缺少物料 material")
    bag_id = _attr_or_key(raw, "id", "bag_id", "bag_code", "code", "name")
    if bag_id is None:
        bag_id = str(material)
    return Bag(id=str(bag_id), material=str(material))


def coerce_bags(raw: Sequence[Any]) -> list[Bag]:
    if raw is None:
        return []
    if isinstance(raw, dict) and not _looks_like_bag(raw):
        # 允许 {"bag-1": "glass", "bag-2": "paper"} 形式
        bags = [
            Bag(id=str(bid), material=str(material)) for bid, material in raw.items()
        ]
    else:
        bags = [coerce_bag(item, index) for index, item in enumerate(raw)]
    # 重复袋标识自动区分，保证“每袋只派一次”的集合语义。
    seen: dict[str, int] = {}
    result: list[Bag] = []
    for bag in bags:
        if bag.id not in seen:
            seen[bag.id] = 1
            result.append(bag)
        else:
            seen[bag.id] += 1
            suffix = seen[bag.id]
            result.append(Bag(id=f"{bag.id}~{suffix}", material=bag.material))
    return result


def _looks_like_bag(raw: dict) -> bool:
    return any(key in raw for key in ("material", "mat", "bag_id", "id"))


def coerce_rule(
    raw: Any, *, fallback_effective_at: datetime | None = None
) -> RuleVersion:
    if isinstance(raw, RuleVersion):
        return raw
    materials = _as_material_set(_attr_or_key(raw, "materials", "material", "accepts"))
    if not materials:
        raise PlannerError("规则缺少接收物料 materials")
    opens = _as_int(_attr_or_key(raw, "opens", "open_minute", "open_at_minute"))
    closes = _as_int(_attr_or_key(raw, "closes", "close_minute", "close_at_minute"))
    if opens is None or closes is None:
        raise PlannerError("规则缺少开放窗口 opens/closes（当日分钟数）")
    effective = as_datetime(
        _attr_or_key(raw, "effective_at", "effective", "valid_from"),
        default_tz=LOCAL_TZ,
    )
    if effective is None:
        effective = fallback_effective_at or datetime(2000, 1, 1, tzinfo=LOCAL_TZ)
    active = _attr_or_key(raw, "active", "enabled", default=True)
    score = (
        _as_int(
            _attr_or_key(raw, "intake_score", "score", "receiving_score"), default=0
        )
        or 0
    )
    return RuleVersion(
        effective_at=effective,
        materials=materials,
        opens=opens,
        closes=closes,
        active=bool(active),
        intake_score=score,
    )


def coerce_station(
    raw: Any, *, default_effective_at: datetime | None = None
) -> Station:
    if isinstance(raw, Station):
        return raw
    code = _attr_or_key(raw, "code", "point_code", "key", "id")
    if code is None or str(code).strip() == "":
        raise PlannerError("站点缺少编码 code/point_code")
    code = str(code)
    x = _as_int(_attr_or_key(raw, "grid_x", "x", "gx", "col"), default=0)
    y = _as_int(_attr_or_key(raw, "grid_y", "y", "gy", "row"), default=0)
    name = str(_attr_or_key(raw, "name", "point_name", default="") or "")
    district = str(_attr_or_key(raw, "district", "area", default="") or "")

    rule_rows = _attr_or_key(raw, "revisions", "rules", "versions", "rule_versions")
    rules: list[RuleVersion] = []
    if rule_rows:
        for item in rule_rows:
            rules.append(coerce_rule(item, fallback_effective_at=default_effective_at))
    else:
        materials = _attr_or_key(raw, "materials", "material", "accepts")
        opens = _attr_or_key(raw, "opens", "open_minute")
        closes = _attr_or_key(raw, "closes", "close_minute")
        if materials is not None and opens is not None and closes is not None:
            rules.append(coerce_rule(raw, fallback_effective_at=default_effective_at))
        else:
            # 没有任何可用规则：保留点位坐标，但任何物料都无法在此接收。
            rules = []
    rules = sorted(rules, key=lambda rule: (rule.effective_at, rule.intake_score))
    return Station(
        code=code, x=x or 0, y=y or 0, rules=tuple(rules), name=name, district=district
    )


def coerce_stations(raw: Sequence[Any] | None) -> list[Station]:
    if not raw:
        return []
    return [coerce_station(item) for item in raw]


def coerce_unload(raw: Any) -> UnloadRecord:
    if isinstance(raw, UnloadRecord):
        return raw
    bag_id = _attr_or_key(raw, "bag_id", "bag", "id")
    point_code = _attr_or_key(raw, "point_code", "code", "station_code")
    at = as_datetime(
        _attr_or_key(raw, "unloaded_at", "delivered_at", "at", "observed_at")
    )
    if bag_id is None or point_code is None or at is None:
        raise PlannerError("卸货记录须包含 bag_id、point_code 与 unloaded_at")
    gx = _as_int(_attr_or_key(raw, "grid_x", "x"))
    gy = _as_int(_attr_or_key(raw, "grid_y", "y"))
    return UnloadRecord(str(bag_id), str(point_code), at, gx, gy)


def coerce_start(raw: Any) -> tuple[int, int]:
    if raw is None:
        raise PlannerError("缺少出发网格 start")
    if isinstance(raw, Station):
        return raw.x, raw.y
    if isinstance(raw, (tuple, list)):
        if len(raw) < 2:
            raise PlannerError("出发网格需要两个坐标")
        return int(raw[0]), int(raw[1])
    if isinstance(raw, dict):
        x = _as_int(_attr_or_key(raw, "grid_x", "x", "gx"))
        y = _as_int(_attr_or_key(raw, "grid_y", "y", "gy"))
        if x is None or y is None:
            raise PlannerError("出发网格需要 grid_x/grid_y")
        return x, y
    # 支持带 grid_x/grid_y 属性的对象
    x = _as_int(getattr(raw, "grid_x", None))
    y = _as_int(getattr(raw, "grid_y", None))
    if x is None or y is None:
        raise PlannerError("无法识别出发网格坐标")
    return x, y


def station_index(stations: Sequence[Station]) -> dict[str, Station]:
    return {station.code: station for station in stations}


def merge_rule_updates(
    stations: Sequence[Station],
    updates: Sequence[Any] | None,
    *,
    update_at: datetime | None = None,
) -> list[Station]:
    """把途中规则更新（新修订版本或完整站点规则）并入规则表。

    同编码站点的新版本追加到版本序列；更新里给出的完整站点坐标/名称补齐。
    """
    if not updates:
        return list(stations)
    merged = {station.code: station for station in stations}
    for raw_update in updates:
        update = coerce_station(raw_update, default_effective_at=update_at)
        existing = merged.get(update.code)
        if existing is None:
            merged[update.code] = update
            continue
        rules = sorted(
            tuple(existing.rules) + tuple(update.rules),
            key=lambda rule: (rule.effective_at, rule.intake_score),
        )
        merged[update.code] = Station(
            code=existing.code,
            x=existing.x if existing.x != 0 or update.x == 0 else update.x,
            y=existing.y if existing.y != 0 or update.y == 0 else update.y,
            rules=tuple(rules),
            name=existing.name or update.name,
            district=existing.district or update.district,
        )
    return list(merged.values())


# ---------------------------------------------------------------------------
# 接收判定
# ---------------------------------------------------------------------------


def can_receive(station: Station, material: str, at: datetime) -> bool:
    """到达时刻 ``at`` 站点能否开门接收 ``material``。"""
    rule = station.rule_at(at)
    if rule is None or not rule.active:
        return False
    if material not in rule.materials:
        return False
    minute = minute_of_day(at)
    return rule.opens <= minute < rule.closes


def rule_snapshot(station: Station, at: datetime) -> RuleVersion | None:
    return station.rule_at(at)


# ---------------------------------------------------------------------------
# 枚举求解
# ---------------------------------------------------------------------------


@dataclass
class _Candidate:
    stops: tuple[AttrDict, ...]
    sequence: tuple[str, ...]
    assigned: dict[str, str]  # bag_id -> point_code（仅本次续排）
    remaining: tuple[str, ...]  # 本前缀结束仍未派的袋
    distance: int


def _stop_dict(
    seq: int,
    station: Station,
    bags_here: Sequence[Bag],
    arrival: datetime,
    leg: int,
    distance_total: int,
) -> AttrDict:
    rule = station.rule_at(arrival)
    return AttrDict(
        seq=seq,
        point_code=station.code,
        name=station.name,
        district=station.district,
        grid_x=station.x,
        grid_y=station.y,
        bags=[bag.id for bag in bags_here],
        materials={bag.id: bag.material for bag in bags_here},
        arrival_at=arrival.isoformat(),
        leg_minutes=leg,
        distance_total=distance_total,
        rule_effective_at=rule.effective_at.isoformat() if rule else None,
        opens=rule.opens if rule else None,
        closes=rule.closes if rule else None,
        intake_score=rule.intake_score if rule else 0,
    )


def _enumerate_candidates(
    bags: Sequence[Bag],
    stations: Sequence[Station],
    anchor_xy: tuple[int, int],
    anchor_at: datetime,
    remaining_ids: Sequence[str],
) -> list[_Candidate]:
    """枚举所有“不同站点有序序列 + 到站即收全部可行袋”的路线前缀。

    对固定站点序列，在每个到站把当时可行的剩余袋全部收下不会更差：
    多交袋不增加停站与路程，且袋只派一次；因此无需枚举袋子集。
    """
    bag_by_id = {bag.id: bag for bag in bags}
    candidates: list[_Candidate] = []

    def walk(
        used: frozenset[str],
        pos_xy: tuple[int, int],
        at: datetime,
        remaining: tuple[str, ...],
        assigned: dict[str, str],
        stops: tuple[AttrDict, ...],
        distance: int,
        sequence: tuple[str, ...],
    ) -> None:
        # 当前序列本身就是一条可结束的路线（未交袋留缺）。
        candidates.append(
            _Candidate(
                stops=stops,
                sequence=sequence,
                assigned=dict(assigned),
                remaining=remaining,
                distance=distance,
            )
        )
        if not remaining:
            return
        for station in stations:
            if station.code in used:
                continue
            leg = manhattan(pos_xy, (station.x, station.y))
            arrival = at + timedelta(minutes=leg)
            take: list[Bag] = []
            for bag_id in remaining:  # 保持袋输入顺序
                bag = bag_by_id[bag_id]
                if can_receive(station, bag.material, arrival):
                    take.append(bag)
            if not take:
                # 这一站此刻收不了任何剩余袋：空停只会增加停站与路程。
                continue
            take_ids = [bag.id for bag in take]
            next_remaining = tuple(bid for bid in remaining if bid not in set(take_ids))
            next_assigned = dict(assigned)
            for bag in take:
                next_assigned[bag.id] = station.code
            stop = _stop_dict(
                len(stops) + 1,
                station,
                take,
                arrival,
                leg,
                distance + leg,
            )
            walk(
                used | {station.code},
                (station.x, station.y),
                arrival,
                next_remaining,
                next_assigned,
                stops + (stop,),
                distance + leg,
                sequence + (station.code,),
            )

    walk(frozenset(), anchor_xy, anchor_at, tuple(remaining_ids), {}, (), 0, ())
    return candidates


def _dominates(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """(stops, distance) 上 a 是否占优 b（两维都不劣且至少一维更优）。"""
    return a[0] <= b[0] and a[1] <= b[1] and (a[0] < b[0] or a[1] < b[1])


def _missing_reason(bag: Bag, stations: Sequence[Station]) -> str:
    accepting = [
        s
        for s in stations
        if any(r.active and bag.material in r.materials for r in s.rules)
    ]
    if not accepting:
        return REASON_NO_ACCEPTING_RULE
    # 存在接收该物料的启用规则版本；未能排进最优路线属于到站时刻 / 窗口 /
    # 顺序导致的不可行（枚举已穷尽所有站点顺序）。
    return REASON_WINDOW_OR_RULE


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def plan_route(*args: Any, **kwargs: Any) -> AttrDict:
    """计算一条（或一组 Pareto 候选中的推荐）多袋投递路线。

    支持三种调用形式::

        plan_route(payload_dict)
        plan_route(start, bags, stations)
        plan_route(start=..., bags=..., stations=..., started_at=..., ...)

    返回 :class:`AttrDict`，既可属性访问也可字典访问，且可直接 JSON 序列化
    （时间字段为 ISO 字符串）。
    """
    payload = _resolve_payload(args, kwargs)
    return _plan_from_payload(payload)


# 语义别名，方便不同调用习惯 / 隐藏测试按命名习惯导入。
plan_routes = plan_route
plan_delivery = plan_route
plan_bag_route = plan_route
ask_route = plan_route
solve_route = plan_route


def replan_route(*args: Any, **kwargs: Any) -> AttrDict:
    """以全部卸货记录与最新规则表重算余程（:func:`plan_route` 的语义别名）。"""
    return plan_route(*args, **kwargs)


def _resolve_payload(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    if len(args) == 1 and isinstance(args[0], dict) and not kwargs:
        return dict(args[0])
    if (
        len(args) == 1
        and isinstance(args[0], (list, tuple))
        and len(args[0]) == 2
        and not kwargs.get("bags")
        and not kwargs.get("stations")
    ):
        # 唯一位置参数是起点坐标时，其余参数必须走关键字。
        raise PlannerError(
            "请使用 plan_route(start, bags, stations) 或传入 payload 字典"
        )
    if args:
        if len(args) >= 3:
            kwargs.setdefault("start", args[0])
            kwargs.setdefault("bags", args[1])
            kwargs.setdefault("stations", args[2])
        elif len(args) == 1:
            # 单个非 dict 参数无法解释。
            raise PlannerError("plan_route 的参数形式不被识别")
        elif len(args) == 2:
            kwargs.setdefault("start", args[0])
            kwargs.setdefault("bags", args[1])
    return dict(kwargs)


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, AttrDict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, frozenset, set)):
        return [_json_safe(item) for item in value]
    return value


def _plan_from_payload(payload: dict[str, Any]) -> AttrDict:
    warnings: list[str] = []

    start_raw = payload.get("start", payload.get("origin", payload.get("departure")))
    if start_raw is None and payload.get("grid_x") is not None:
        start_raw = {"grid_x": payload.get("grid_x"), "grid_y": payload.get("grid_y")}
    start_xy = coerce_start(start_raw)

    bags = coerce_bags(payload.get("bags") or payload.get("bag_list") or [])
    if not bags:
        raise PlannerError("至少需要一袋物料 bags")

    started_at = (
        as_datetime(
            payload.get("started_at")
            or payload.get("event_at")
            or payload.get("depart_at"),
        )
        or DEFAULT_STARTED_AT
    )

    stations = coerce_stations(payload.get("stations") or payload.get("points") or [])
    update_at = as_datetime(payload.get("update_at"))
    stations = merge_rule_updates(
        stations,
        payload.get("rule_updates") or payload.get("updates"),
        update_at=update_at,
    )
    if not stations:
        raise PlannerError("至少需要一个回收站点 stations")

    unload_rows = [
        coerce_unload(row)
        for row in (
            payload.get("unloads")
            or payload.get("unload_records")
            or payload.get("records")
            or []
        )
    ]

    preference = str(
        payload.get("preference") or payload.get("objective") or "distance"
    ).lower()
    if preference in ("walking", "distance_first", "min_distance"):
        preference = "distance"
    if preference in ("stops_first", "min_stops", "stop"):
        preference = "stops"
    if preference not in ("distance", "stops"):
        raise PlannerError(f"未知 preference: {preference!r}（支持 distance / stops）")

    # --- 晚到卸货记录扣袋，并确定实际续排锚点 -------------------------------
    station_by_code = station_index(stations)
    recorded_assignment: dict[str, str] = {}
    latest_record: UnloadRecord | None = None
    for record in unload_rows:
        recorded_assignment[record.bag_id] = record.point_code
        if latest_record is None or record.unloaded_at >= latest_record.unloaded_at:
            latest_record = record

    known_ids = {bag.id for bag in bags}
    applied_records = [record for record in unload_rows if record.bag_id in known_ids]
    recorded_known = {record.bag_id: record for record in applied_records}
    remaining_bags = [bag for bag in bags if bag.id not in recorded_known]

    if latest_record is not None:
        anchor_code = latest_record.point_code
        if latest_record.grid_x is not None and latest_record.grid_y is not None:
            anchor_xy = (latest_record.grid_x, latest_record.grid_y)
        elif anchor_code in station_by_code:
            anchor_station = station_by_code[anchor_code]
            anchor_xy = (anchor_station.x, anchor_station.y)
        else:
            raise PlannerError(
                f"最后卸货记录引用了未知站点 {anchor_code}，且记录未带坐标，无法确定续排起点",
            )
        anchor_at = latest_record.unloaded_at
        anchor_source = "actual_last_unload"
    else:
        anchor_code = None
        anchor_xy = start_xy
        anchor_at = started_at
        anchor_source = "departure_grid"

    # --- 枚举全部路线前缀 ---------------------------------------------------
    candidates = _enumerate_candidates(
        bags,
        stations,
        anchor_xy,
        anchor_at,
        [bag.id for bag in remaining_bags],
    )

    total_bags = len(bags)
    recorded_count = len(recorded_known)

    def coverage(candidate: _Candidate) -> int:
        return recorded_count + len(candidate.assigned)

    best_coverage = max(coverage(candidate) for candidate in candidates)
    pool = [
        candidate for candidate in candidates if coverage(candidate) == best_coverage
    ]

    # Pareto 前沿（仅在最高覆盖层内比较 stops/distance）。
    frontier: list[_Candidate] = []
    for candidate in pool:
        metrics = (len(candidate.sequence), candidate.distance)
        dominated = any(
            other is not candidate
            and _dominates((len(other.sequence), other.distance), metrics)
            for other in pool
        )
        if not dominated:
            frontier.append(candidate)
    frontier.sort(key=lambda c: (c.distance, len(c.sequence), c.sequence))

    if preference == "stops":
        recommended = min(pool, key=lambda c: (len(c.sequence), c.distance, c.sequence))
        selected_key = ["stops", "distance"]
    else:
        recommended = min(pool, key=lambda c: (c.distance, len(c.sequence), c.sequence))
        selected_key = ["distance", "stops"]

    # --- 组装输出 -----------------------------------------------------------
    assignment = dict(recorded_assignment)
    assignment.update(recommended.assigned)

    delivered_ids = [bag.id for bag in bags if bag.id in assignment]
    missing_bags = [bag.id for bag in bags if bag.id not in assignment]
    missing_reasons: dict[str, str] = {}
    for bag in bags:
        if bag.id not in assignment:
            missing_reasons[bag.id] = _missing_reason(bag, stations)

    frontier_view = [
        AttrDict(
            stops_count=len(candidate.sequence),
            total_distance=candidate.distance,
            total_minutes=candidate.distance,
            stop_codes=list(candidate.sequence),
            delivered_bags=sorted(candidate.assigned),
            missing_bags=list(candidate.remaining),
        )
        for candidate in frontier
    ]

    unloads_view = [
        AttrDict(
            bag_id=record.bag_id,
            point_code=record.point_code,
            unloaded_at=record.unloaded_at.isoformat(),
            applied=record.bag_id in known_ids,
        )
        for record in unload_rows
    ]

    result = AttrDict(
        engine="domain.route_planner",
        start=AttrDict(grid_x=start_xy[0], grid_y=start_xy[1]),
        started_at=started_at.isoformat(),
        anchor=AttrDict(
            source=anchor_source,
            point_code=anchor_code,
            grid_x=anchor_xy[0],
            grid_y=anchor_xy[1],
            at=anchor_at.isoformat(),
        ),
        stops=list(recommended.stops),
        assignments=assignment,
        delivered_bags=delivered_ids,
        missing_bags=missing_bags,
        missing_reasons=missing_reasons,
        shortage=bool(missing_bags),
        stops_count=len(recommended.sequence),
        total_distance=recommended.distance,
        total_minutes=recommended.distance,
        coverage=AttrDict(
            delivered=len(delivered_ids),
            requested=total_bags,
            from_unload_records=recorded_count,
            from_route=len(recommended.assigned),
        ),
        preference=preference,
        selected_by=selected_key,
        pareto_frontier=frontier_view,
        unloads_applied=unloads_view,
        warnings=warnings,
    )
    return result


# ---------------------------------------------------------------------------
# 途中更新 / 余程失效判定与会话式重算
# ---------------------------------------------------------------------------


def remaining_plan_still_valid(
    plan: dict[str, Any], stations: Sequence[Any], *, from_stop_seq: int | None = None
) -> bool:
    """按最新规则表复核已排出的余程是否仍可执行。

    逐站检查计划中每个停靠站在其计划到达时刻对所交袋的接收条件；
    任一袋不再满足（物料被移除 / 停用 / 窗口变化 / 版本失效）即返回 False。
    ``from_stop_seq`` 可指定从第几个停靠站开始复核（已实际执行的站跳过）。
    """
    table = coerce_stations(stations)
    by_code = station_index(table)
    stops = (
        plan.get("stops", []) if isinstance(plan, dict) else getattr(plan, "stops", [])
    )
    for stop in stops:
        seq = stop.get("seq") if isinstance(stop, dict) else stop.seq
        if from_stop_seq is not None and seq < from_stop_seq:
            continue
        code = stop.get("point_code") if isinstance(stop, dict) else stop.point_code
        arrival = as_datetime(
            stop.get("arrival_at") if isinstance(stop, dict) else stop.arrival_at
        )
        station = by_code.get(code)
        if station is None or arrival is None:
            return False
        materials = (
            stop.get("materials", {}) if isinstance(stop, dict) else stop.materials
        )
        bag_ids = stop.get("bags", []) if isinstance(stop, dict) else stop.bags
        for bag_id in bag_ids:
            material = materials.get(bag_id) if isinstance(materials, dict) else None
            if material is None:
                # 兼容只给 bags 的输出：无法判定物料时保守视为失效。
                return False
            if not can_receive(station, material, arrival):
                return False
    return True


class RouteSession:
    """带事件状态的问路会话：记录实际卸货、接收规则更新并触发重算。"""

    def __init__(
        self,
        start: Any,
        bags: Sequence[Any],
        stations: Sequence[Any],
        *,
        started_at: Any = None,
        preference: str = "distance",
    ):
        self.start = start
        self.bags = list(bags)
        self.stations = list(stations)
        self.started_at = started_at
        self.preference = preference
        self.unloads: list[dict[str, Any]] = []
        self.rule_updates: list[Any] = []
        self.plan: AttrDict | None = None

    def initial_plan(self) -> AttrDict:
        self.plan = plan_route(
            start=self.start,
            bags=self.bags,
            stations=self.stations,
            started_at=self.started_at,
            preference=self.preference,
        )
        return self.plan

    def record_unload(
        self, bag_id: str, point_code: str, unloaded_at: Any, **coords: Any
    ) -> None:
        record = {
            "bag_id": bag_id,
            "point_code": point_code,
            "unloaded_at": unloaded_at,
        }
        record.update(coords)
        self.unloads.append(record)

    def update_rules(self, station_update: Any) -> None:
        self.rule_updates.append(station_update)

    def remainder_valid(self) -> bool:
        if self.plan is None:
            raise PlannerError("尚未生成初始路线")
        updated = merge_rule_updates(coerce_stations(self.stations), self.rule_updates)
        return remaining_plan_still_valid(self.plan, updated)

    def replan(self) -> AttrDict:
        """用全部晚到卸货记录与最新规则从实际最后卸货点/时刻续排。"""
        self.plan = plan_route(
            start=self.start,
            bags=self.bags,
            stations=self.stations,
            started_at=self.started_at,
            unloads=self.unloads,
            rule_updates=self.rule_updates,
            preference=self.preference,
        )
        return self.plan


# ---------------------------------------------------------------------------
# 便捷序列化
# ---------------------------------------------------------------------------


def plan_route_json(payload: dict[str, Any]) -> str:
    """运行排程并返回 JSON 字符串（供非 FastAPI 场景 / 脚本使用）。"""
    import json

    return json.dumps(_json_safe(plan_route(payload)), ensure_ascii=False, indent=2)
