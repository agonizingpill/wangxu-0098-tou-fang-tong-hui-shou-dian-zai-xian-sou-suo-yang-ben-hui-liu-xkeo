-- 问路排程：保存每次多袋路线计算的请求快照与结果，以及晚到的实际卸货记录。
-- 与投放网络主表解耦：请求可携带内联站点，也可引用 drop_points 的有效版本。

CREATE TABLE route_plans (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    parent_id bigint REFERENCES route_plans(id),
    actor_id bigint REFERENCES users(id),
    preference text NOT NULL DEFAULT 'distance'
        CHECK (preference IN ('distance','stops')),
    request jsonb NOT NULL,
    result jsonb NOT NULL,
    shortage boolean NOT NULL DEFAULT false,
    missing_count integer NOT NULL DEFAULT 0 CHECK (missing_count >= 0),
    stops_count smallint NOT NULL DEFAULT 0 CHECK (stops_count >= 0),
    total_distance integer NOT NULL DEFAULT 0 CHECK (total_distance >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_route_plans_parent ON route_plans(parent_id);
CREATE INDEX idx_route_plans_actor ON route_plans(actor_id);

-- 每条卸货记录按“计划 + 袋”唯一：每袋只派一次，迟到记录到达时扣袋并可更正落点。
CREATE TABLE route_unloads (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    plan_id bigint NOT NULL REFERENCES route_plans(id) ON DELETE CASCADE,
    bag_id text NOT NULL,
    point_code text NOT NULL,
    unloaded_at timestamptz NOT NULL,
    note text,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (plan_id, bag_id)
);

CREATE INDEX idx_route_unloads_plan ON route_unloads(plan_id);
