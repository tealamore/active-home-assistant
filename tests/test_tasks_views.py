from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from assistant import settings, tasks
from assistant.commands import quiet, rest, status, today
from tests.helpers import add_task, sub

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)  # Sat 12:00 Chicago
DAY = date(2026, 12, 12)


async def test_today_layout_matches_plugin_order(conn):
    await add_task(conn, "Take meds", projects=["Static Day"])
    await add_task(conn, "Call dentist (10)")
    await add_task(conn, "Mow back (20)", category="outside")
    await add_task(conn, "Laundry (60)", category="home",
                   subtasks=[sub("switch (5)", 5), sub("put away (10)", 10), sub("wash (5)", 5, done=True)])
    await add_task(conn, "Fix bike (30)", blocked=True)
    await add_task(conn, "Clean (15)", category="home", pick_options=["kitchen", "office"])
    await add_task(conn, "Think about stuff")
    await add_task(conn, "Late thing (5)", due="2026-12-10")
    await add_task(conn, "Tomorrow (5)", due="2026-12-13")
    await add_task(conn, "Done (5)", completed_at=NOW)

    text, buttons = await today.today(conn, NOW, CHI)
    lines = text.splitlines()
    headings = [ln for ln in lines if ln and not ln.startswith(" ")]
    # outside avg weight 3 < home avg (12+6+4)/3; Uncategorized last, then no estimate.
    assert headings[:7] == ["Overdue", "static day", "blocked", "outside", "home", "Uncategorized",
                            tasks.NO_ESTIMATE]
    assert "      ◦ switch (5)" in lines and "      ◦ wash (5)" not in lines
    assert any(ln.startswith("      → ") for ln in lines)
    assert "Tomorrow" not in text and "Done (5)" not in text
    assert len(buttons) == 8 and all(b[0][1].startswith("tdone:") for b in buttons)


async def test_empty_today(conn):
    text, buttons = await today.today(conn, NOW, CHI)
    assert text == "Nothing due today." and buttons == []


def test_daily_choice_is_stable_per_day():
    t = {"id": 7, "pick_options": ["a", "b", "c", "d", "e"]}
    assert tasks.daily_choice(t, DAY) == tasks.daily_choice(t, DAY)
    picks = {tasks.daily_choice(t, DAY + timedelta(days=i)) for i in range(30)}
    assert len(picks) > 1
    assert tasks.daily_choice({"id": 1, "pick_options": []}, DAY) is None


def test_task_weight_uses_open_unblocked_subtasks():
    t = {"minutes": 60, "trackable": False,
         "subtasks": [sub("a (5)", 5), sub("b (10)", 10, blocked=True), sub("c (20)", 20, done=True)]}
    assert tasks.task_weight(t) == (12, 1)
    assert tasks.task_weight({"minutes": 100, "trackable": True, "subtasks": []}) == (12, 1)


async def test_confirm_prompt(conn):
    tid = await add_task(conn, "Mow (20)")
    text, buttons = await today.confirm_prompt(conn, tid)
    assert text == 'Complete "Mow (20)" in Asana?'
    assert buttons == [[("Yes, complete it", f"tconf:{tid}"), ("Cancel", f"tno:{tid}")]]
    assert (await today.confirm_prompt(conn, 999999))[1] is None


async def test_rest_modes(conn):
    assert not await settings.resting(conn, NOW)
    msg = await rest.set_rest(conn, "2h", NOW, CHI)
    assert msg.startswith("Resting until Sat 14:00")
    assert await settings.resting(conn, NOW) and not await settings.resting(conn, NOW + timedelta(hours=3))
    msg = await rest.set_rest(conn, "tonight", NOW, CHI)
    assert msg.startswith("Resting until Sun 08:30")
    assert await rest.rest_minutes(conn, 60, NOW, CHI) == await rest.set_rest(conn, "1h", NOW, CHI)
    assert "Try /rest" in await rest.set_rest(conn, "forever", NOW, CHI)
    assert "Try /rest" in await rest.set_rest(conn, "2h lol", NOW, CHI)
    await rest.back(conn)
    assert not await settings.resting(conn, NOW)


async def test_tonight_when_already_quiet(conn):
    late = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)  # 23:00 Chicago
    assert (await rest.tonight_end(conn, late, CHI)).astimezone(CHI).hour == 8


async def test_quiet_hours_command(conn):
    assert await quiet.set_quiet(conn, "23:00-07:30") == "Quiet hours set to 23:00–07:30. Timers you set still go off."
    assert await settings.get(conn, "quiet_hours") == {"start": "23:00", "end": "07:30"}
    assert "Try /quiet" in await quiet.set_quiet(conn, "late")


async def test_status(conn):
    from assistant import scheduler
    await scheduler.schedule(conn, "timer", NOW + timedelta(minutes=5), {"label": "tea"})
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at) VALUES ('r4', 'x', %s)", (NOW,))
    text = await status.status(conn, NOW, CHI, NOW - timedelta(minutes=3), 0, ["Laundry: Washing."])
    assert text.splitlines() == [
        "Rest: off", "Quiet hours: 22:30–08:30", "Nudges today: 1 (cap 6)", "Laundry: Washing.",
        "Next up:", "  - Sat 12:05  tea", "Last Asana sync: 3m ago",
    ]
    await rest.set_rest(conn, "1h", NOW, CHI)
    text = await status.status(conn, NOW, CHI, None, 4, [])
    assert "Rest: on until Sat 13:00" in text and "not yet" in text and "failing: 4" in text
    off = await status.status(conn, NOW, CHI, None, 0, [], asana_on=False)
    assert "Asana: turned off" in off and "Last Asana sync" not in off


async def log_category(conn, name_key, category):
    await conn.execute("INSERT INTO category_log VALUES (%s, %s, now())", (name_key, category))


async def test_uncategorized_task_gets_category_from_log(conn):
    await log_category(conn, "water plants", "home")
    await add_task(conn, "Water Plants (20)")
    await add_task(conn, "Sweep (10)", category="home")
    await add_task(conn, "Something new (5)")
    tid = await add_task(conn, "Water plants (5)", category="outside")  # its own category wins

    items = await tasks.open_due_by(conn, DAY)
    by_name = {t["name"]: t for t in items}
    assert by_name["Water Plants (20)"]["guessed_category"] == "home"
    assert by_name["Something new (5)"]["guessed_category"] is None
    assert by_name["Water plants (5)"]["guessed_category"] is None
    assert (await tasks.get(conn, tid))["category"] == "outside"

    text = tasks.format_today(items, DAY)
    lines = text.splitlines()
    home = lines.index("home")
    assert "  • Water Plants (20) (category guessed)" in lines[home:lines.index("Uncategorized")]
    assert "  • Sweep (10)" in lines


async def test_get_guesses_category_and_handles_missing(conn):
    await log_category(conn, "sweep", "home")
    tid = await add_task(conn, "Sweep (10)")
    assert (await tasks.get(conn, tid))["guessed_category"] == "home"
    assert await tasks.get(conn, 999999) is None
