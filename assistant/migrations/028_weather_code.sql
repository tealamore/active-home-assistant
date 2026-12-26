-- What the weather is, not only how likely rain is: a WMO code, such as 75 for heavy snow and 95 for a
-- thunderstorm. Like the rain, it's about the hour that ends at `hour`.
ALTER TABLE weather_forecast ADD COLUMN weather_code smallint CHECK (weather_code BETWEEN 0 AND 99);
