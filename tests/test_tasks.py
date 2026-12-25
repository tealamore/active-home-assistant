from datetime import date, timedelta

from assistant import tasks


def test_daily_choice_is_stable_per_day():
    day, t = date(2026, 12, 12), {"id": 7, "pick_options": ["a", "b", "c", "d", "e"]}
    assert tasks.daily_choice(t, day) == tasks.daily_choice(t, day)
    picks = {tasks.daily_choice(t, day + timedelta(days=i)) for i in range(30)}
    assert len(picks) > 1
    assert tasks.daily_choice({"id": 1, "pick_options": []}, day) is None
