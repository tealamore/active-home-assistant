-- Hourly forecast from Open-Meteo, refreshed at most hourly by the weather loop.
-- The decision code reads only this table and never calls the API itself, so an
-- outage can't slow or break anything. Null means the API had no value for that hour.
CREATE TABLE weather_forecast (
    hour         timestamptz PRIMARY KEY,   -- start of the hour, UTC
    precip_prob  real CHECK (precip_prob BETWEEN 0 AND 100),
    precip_mm    real CHECK (precip_mm >= 0),
    fetched_at   timestamptz NOT NULL
);
