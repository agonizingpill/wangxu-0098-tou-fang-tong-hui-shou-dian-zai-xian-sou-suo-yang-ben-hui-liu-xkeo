"""问路排程的持久化与网络快照装配。

路线计算本身是 :mod:`domain.route_planner` 的纯函数；本模块只负责：

* 把数据库中按咨询时刻生效的回收点版本装成引擎站点输入；
* 保存每次问路的请求快照与结果（含指标冗余列，便于审计/列表）；
* 保存晚到卸货记录，并在重算时把它们作为权威已交袋状态。
"""

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain.catalog import effective_points
from domain.route_planner import _json_safe


def stations_from_rows(rows) -> list[dict]:
    """把 ``effective_points`` 的 dict 行转成引擎可接受的站点 dict。

    每行已经是查询时刻生效的最新修订（含 materials/opens/closes/active），
    因此映射为单版本内联规则；未来时刻的新版本由途中 rule_updates 追加。
    """
    stations = []
    for row in rows:
        stations.append(
            {
                "code": row["code"],
                "name": row.get("name") or "",
                "district": row.get("district") or "",
                "grid_x": row["grid_x"],
                "grid_y": row["grid_y"],
                "materials": list(row["materials"] or []),
                "opens": row["opens"],
                "closes": row["closes"],
                "active": bool(row["active"]),
                "intake_score": row.get("intake_score") or 0,
                "effective_at": row["effective_at"].isoformat()
                if row.get("effective_at")
                else None,
                "revision_id": row.get("revision_id"),
            }
        )
    return stations


def network_stations(conn, at) -> list[dict]:
    return stations_from_rows(effective_points(conn, at))


def save_plan(
    conn,
    payload: dict,
    result: dict,
    actor_id: int | None,
    parent_id: int | None = None,
) -> dict:
    row = conn.execute(
        """INSERT INTO route_plans
               (parent_id, actor_id, preference, request, result,
                shortage, missing_count, stops_count, total_distance)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
           RETURNING id, parent_id, created_at""",
        (
            parent_id,
            actor_id,
            result.get("preference", payload.get("preference", "distance")),
            Jsonb(_json_safe(payload)),
            Jsonb(_json_safe(result)),
            bool(result.get("shortage")),
            len(result.get("missing_bags", [])),
            int(result.get("stops_count", 0)),
            int(result.get("total_distance", 0)),
        ),
    ).fetchone()
    return row


def get_plan(conn, plan_id: int) -> dict | None:
    return conn.execute(
        """SELECT id, parent_id, actor_id, preference, request, result,
                  shortage, missing_count, stops_count, total_distance, created_at
             FROM route_plans WHERE id=%s""",
        (plan_id,),
    ).fetchone()


def require_plan(conn, plan_id: int) -> dict:
    row = get_plan(conn, plan_id)
    if row is None:
        raise DomainError(404, "未找到问路排程单")
    return row


def add_unloads(conn, plan_id: int, records: list[dict]) -> list[dict]:
    """写入（或按袋更正）实际卸货记录；同一计划同一袋只保留一条。"""
    saved = []
    for record in records:
        row = conn.execute(
            """INSERT INTO route_unloads (plan_id, bag_id, point_code, unloaded_at, note)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (plan_id, bag_id) DO UPDATE
                  SET point_code=EXCLUDED.point_code,
                      unloaded_at=EXCLUDED.unloaded_at,
                      note=EXCLUDED.note,
                      recorded_at=now()
               RETURNING id, plan_id, bag_id, point_code, unloaded_at, note, recorded_at""",
            (
                plan_id,
                record["bag_id"],
                record["point_code"],
                record["unloaded_at"],
                record.get("note"),
            ),
        ).fetchone()
        saved.append(row)
    return saved


def list_unloads(conn, plan_id: int) -> list[dict]:
    return conn.execute(
        """SELECT id, plan_id, bag_id, point_code, unloaded_at, note, recorded_at
             FROM route_unloads WHERE plan_id=%s ORDER BY unloaded_at, id""",
        (plan_id,),
    ).fetchall()


def replan_payload(
    conn, plan_row: dict, extra_updates: list[dict] | None, preference: str | None
) -> dict:
    """从原请求快照 + 已录入卸货记录构造重算输入。

    已持久化的卸货记录是权威状态（晚到记录同样扣袋）；请求快照里若自带
    unloads 也会被表中记录合并覆盖。
    """
    payload = dict(plan_row["request"] or {})
    stored = list_unloads(conn, plan_row["id"])
    payload["unloads"] = [
        {
            "bag_id": row["bag_id"],
            "point_code": row["point_code"],
            "unloaded_at": row["unloaded_at"].isoformat()
            if hasattr(row["unloaded_at"], "isoformat")
            else row["unloaded_at"],
        }
        for row in stored
    ]
    updates = list(payload.get("rule_updates") or [])
    if extra_updates:
        updates.extend(extra_updates)
    if updates:
        payload["rule_updates"] = updates
    if preference:
        payload["preference"] = preference
    return payload
