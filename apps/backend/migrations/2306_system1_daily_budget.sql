CREATE TABLE system1_daily_budget (
    utc_day date PRIMARY KEY,
    calls bigint NOT NULL CHECK (calls > 0)
);
