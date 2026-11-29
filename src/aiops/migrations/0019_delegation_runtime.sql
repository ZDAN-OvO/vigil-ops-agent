-- 保留旧委派的状态和接收时间，另记实际入场、回执与复用观测。
ALTER TABLE delegations
    ADD COLUMN parent_tool_call_id text,
    ADD COLUMN execution_started_at timestamptz,
    ADD COLUMN model text,
    ADD COLUMN failure_code text,
    ADD COLUMN tool_result text,
    ADD COLUMN observation_ids text[] NOT NULL DEFAULT '{}';

CREATE UNIQUE INDEX delegations_parent_call_idx
    ON delegations (investigation_id, parent_tool_call_id)
    WHERE parent_tool_call_id IS NOT NULL;
