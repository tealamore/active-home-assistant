import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import rules, scheduler, settings
from assistant.commands import rest
from assistant.notify import SendError
from tests.fakes import FakeNotifier
from tests.helpers import add_task

CHI = ZoneInfo("America/Chicago")


def at(h, m=0, day=12):
    return datetime(2026, 12, day, h, m, tzinfo=CHI).astimezone(timezone.utc)


async def sent_rules(conn):
    cur = await conn.execute("SELECT rule FROM suggestions ORDER BY id")
    return [r["rule"] for r in await cur.fetchall()]


@pytest.fixture(autouse=True)
async def early_mornings(conn):
    """Quiet hours end at 05:00, so the morning brief (05:00-09:00) stays out of the way."""
    await settings.put(conn, "quiet_hours", {"start": "22:30", "end": "05:00"})


# ----- rules -----

async def test_r1_timed_windows(conn):
    due = at(15)
    await add_task(conn, "Essay (60)", due="2026-12-12", due_at=due)
    for now, window, critical in [(at(15, day=11), "r1:24h", False), (at(12, 30), "r1:3h", True),
                                  (at(14, 30), "r1:1h", True)]:
        (c,) = await rules.r1_deadlines(conn, now, CHI)
        assert (c.rule, c.critical) == (window, critical)
        assert c.text == "Due at Sat 15:00: Essay (60)"
    assert await rules.r1_deadlines(conn, at(15, 1), CHI) == []
    assert await rules.r1_deadlines(conn, at(10, day=11), CHI) == []


async def test_r1_date_only_and_tomorrow(conn):
    await add_task(conn, "Today (5)")
    await add_task(conn, "Tomorrow (5)", due="2026-12-13")
    assert await rules.r1_deadlines(conn, at(8), CHI) == []
    got = {c.rule: c for c in await rules.r1_deadlines(conn, at(9), CHI)}
    assert set(got) == {"r1:9"} and not got["r1:9"].critical
    got = {c.rule: c for c in await rules.r1_deadlines(conn, at(19), CHI)}
    assert set(got) == {"r1:18", "r1:eve"} and got["r1:18"].critical


async def test_r2_digest(conn):
    await add_task(conn, "Late (5)", due="2026-12-10")
    assert await rules.r2_digest(conn, at(9), CHI) == []
    (c,) = await rules.r2_digest(conn, at(10), CHI)
    assert c.subject_key == "digest:2026-12-12" and "Late (5)" in c.text and not c.task_buttons


async def test_r3_brief_only_after_quiet_hours(conn):
    await settings.put(conn, "quiet_hours", {"start": "22:30", "end": "08:30"})
    await add_task(conn, "Meds", projects=["Static Day"])
    assert await rules.r3_brief(conn, at(8), CHI, []) == []
    (c,) = await rules.r3_brief(conn, at(8, 30), CHI, ["Laundry: Drying."])
    assert c.text.startswith("Good morning. Today:\nstatic day") and c.text.endswith("Laundry: Drying.")
    assert await rules.r3_brief(conn, at(13), CHI, []) == []


async def test_r4_limits(conn):
    await add_task(conn, "Five (5)")
    rng = random.Random(0)
    assert await rules.r4_suggest(conn, at(12), CHI, rng) == []
    (c,) = await rules.r4_suggest(conn, at(13), CHI, rng)
    assert c.text == "Got a few minutes? Five (5)" and c.pick_another
    await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at) VALUES ('r2', 'x', %s)", (at(12),))
    assert await rules.r4_suggest(conn, at(13), CHI, rng) == []  # sent within 2h
    assert len(await rules.r4_suggest(conn, at(13), CHI, rng, ignore_limits=True)) == 1


async def test_r4_max_two_per_day(conn):
    await add_task(conn, "Five (5)")
    for h in (8, 9):
        await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at) VALUES ('r4', 'x', %s)", (at(h),))
    assert await rules.r4_suggest(conn, at(14), CHI) == []


async def test_r4_getting_ahead_message(conn):
    await add_task(conn, "Vacuum (20)", due="2026-12-17")
    (c,) = await rules.r4_suggest(conn, at(14), CHI)
    assert c.text.endswith("Getting ahead: due Thu.")


async def test_r5_stale_workflow(conn):
    await conn.execute("INSERT INTO workflows (kind, state, started_at) VALUES ('laundry', 'drying', %s)",
                       (at(9, day=11),))
    assert await rules.r5_stale(conn, at(8, day=12), CHI) == []
    (c,) = await rules.r5_stale(conn, at(10, day=12), CHI)
    assert "over a day" in c.text


# ----- guardrails and run_once -----

async def test_quiet_hours_block_everything(conn):
    await settings.put(conn, "quiet_hours", {"start": "13:00", "end": "15:00"})
    await add_task(conn, "Essay (60)", due_at=at(15))
    n = FakeNotifier()
    assert await rules.run_once(conn, n, at(14, 30), CHI) is None and n.sent == []


async def test_rest_mode_lets_only_critical_through(conn):
    await add_task(conn, "Five (5)")
    await add_task(conn, "Essay (60)", due_at=at(16))
    await rest.set_rest(conn, "2h", at(13), CHI)
    n = FakeNotifier()
    c = await rules.run_once(conn, n, at(13, 1), CHI)  # essay is 3h away: critical
    assert c.rule == "r1:3h"
    assert await rules.run_once(conn, n, at(13, 2), CHI) is None  # R4 suppressed
    assert len(n.sent) == 1


async def test_daily_cap_and_spacing(conn):
    await settings.put(conn, "daily_cap", 2)
    for i in range(3):
        await add_task(conn, f"Late {i} (5)", due="2026-12-11")
    await add_task(conn, "Today (5)")
    n = FakeNotifier()
    c1 = await rules.run_once(conn, n, at(10), CHI)
    assert c1.rule == "r1:9"
    assert await rules.run_once(conn, n, at(10, 30), CHI) is None  # spacing: 45 min
    c2 = await rules.run_once(conn, n, at(11), CHI)
    assert c2 is not None
    assert await rules.run_once(conn, n, at(12), CHI) is None  # cap of 2 reached
    assert await rules.run_once(conn, n, at(16), CHI) is None


async def test_one_per_run_and_critical_first(conn):
    await add_task(conn, "Essay (60)", due_at=at(14))
    await add_task(conn, "Today (5)")
    n = FakeNotifier()
    c = await rules.run_once(conn, n, at(13, 10), CHI)
    assert c.rule == "r1:1h" and len(n.sent) == 1


async def test_dedup_and_dismiss(conn):
    await add_task(conn, "Today (5)")
    n = FakeNotifier()
    await rules.run_once(conn, n, at(9), CHI)
    assert await rules.run_once(conn, n, at(10), CHI) is None  # same nudge isn't repeated
    sid = int(n.last_buttons()["Dismiss"].split(":")[1])
    await rules.respond(conn, sid, "dismiss", at(10), CHI)
    # The 18:00 critical nudge for the same task is also suppressed after Dismiss.
    assert await rules.r1_deadlines(conn, at(18), CHI)
    assert await rules.run_once(conn, n, at(18), CHI) is None


async def test_send_failure_records_nothing(conn):
    class Down:
        async def send(self, text, buttons=None):
            raise SendError("NetworkError")

    await add_task(conn, "Today (5)")
    assert await rules.run_once(conn, Down(), at(9), CHI) is None
    assert await sent_rules(conn) == []


async def test_nudge_buttons(conn):
    await add_task(conn, "Five (5)", gid="9")
    n = FakeNotifier()
    await rules.free(conn, n, at(14), CHI)
    b = n.last_buttons()
    assert list(b) == ["Done", "Snooze 1h", "Dismiss", "Pick another", "Open in Asana"]
    assert b["Open in Asana"] == {"url": "https://app.asana.com/0/0/9"}


def test_open_in_asana_only_for_asana_urls():
    c = rules.Candidate("r4", "k", "t", task={"url": "https://evil.example/x"})
    assert all("Open in Asana" not in [l for l, _ in row] for row in rules.buttons_for(c, 1))


# ----- responses -----

async def test_done_never_touches_asana_and_stops_nudges(conn):
    await add_task(conn, "Today (5)")
    n = FakeNotifier()
    await rules.run_once(conn, n, at(9), CHI)
    sid = int(n.last_buttons()["Done"].split(":")[1])
    text = await rules.respond(conn, sid, "done", at(9, 5), CHI)
    assert "Asana is unchanged" in text
    cur = await conn.execute("SELECT completed_at FROM tasks")
    assert (await cur.fetchone())["completed_at"] is None
    assert await rules.run_once(conn, n, at(18), CHI) is None


async def test_snooze_comes_back_after_an_hour(conn):
    await add_task(conn, "Today (5)")
    n = FakeNotifier()
    await rules.run_once(conn, n, at(9), CHI)
    sid = int(n.last_buttons()["Snooze 1h"].split(":")[1])
    assert (await rules.respond(conn, sid, "snooze", at(9, 5), CHI)).startswith("Snoozed until 10:05")
    handlers = {"nudge_again": rules.nudge_again_handler(n)}
    await scheduler.tick(conn, handlers, at(10), CHI)
    assert len(n.sent) == 1
    await scheduler.tick(conn, handlers, at(10, 5), CHI)
    assert len(n.sent) == 2 and n.sent[1][0] == n.sent[0][0] and "Done" in n.last_buttons()


async def test_snoozed_task_finished_meanwhile_stays_quiet(conn):
    tid = await add_task(conn, "Today (5)")
    n = FakeNotifier()
    await rules.run_once(conn, n, at(9), CHI)
    sid = int(n.last_buttons()["Snooze 1h"].split(":")[1])
    await rules.respond(conn, sid, "snooze", at(9), CHI)
    await conn.execute("UPDATE tasks SET completed_at = now() WHERE id = %s", (tid,))
    await scheduler.tick(conn, {"nudge_again": rules.nudge_again_handler(n)}, at(10), CHI)
    assert len(n.sent) == 1


async def test_free_and_pick_another(conn):
    await add_task(conn, "A (5)", gid="1")
    await add_task(conn, "B (5)", gid="2")
    n = FakeNotifier()
    assert await rules.free(conn, n, at(8), CHI) is None  # ignores the engine's hours
    first = n.sent[-1][0]
    sid = int(n.last_buttons()["Pick another"].split(":")[1])
    text = await rules.pick_another(conn, n, sid, at(8), CHI)
    assert text == f"Skipped: {first}"
    assert n.sent[-1][0] != first
    sid = int(n.last_buttons()["Pick another"].split(":")[1])
    text = await rules.pick_another(conn, n, sid, at(8), CHI)
    assert text.endswith("Nothing to suggest right now. Enjoy the free time!")
    assert set(await sent_rules(conn)) == {"free"}  # /free replies don't count toward the cap


async def test_unknown_suggestion(conn):
    assert await rules.respond(conn, 12345, "done", at(9), CHI) == "That nudge is gone."
    assert await rules.pick_another(conn, FakeNotifier(), 12345, at(9), CHI) == "That nudge is gone."


async def test_brief_is_exempt_from_cap(conn):
    await settings.put(conn, "daily_cap", 0)
    await add_task(conn, "Today (5)")
    n = FakeNotifier()
    c = await rules.run_once(conn, n, at(5, 5), CHI)
    assert c.rule == "r3"
    assert await rules.run_once(conn, n, at(9), CHI) is None  # cap 0 blocks the r1:9 nudge


async def test_snoozed_subject_is_held_back_by_engine(conn):
    await add_task(conn, "Today (5)")
    n = FakeNotifier()
    await rules.run_once(conn, n, at(9), CHI)
    sid = int(n.last_buttons()["Snooze 1h"].split(":")[1])
    await rules.respond(conn, sid, "snooze", at(9, 1), CHI)
    await settings.put(conn, "daily_cap", 10)
    assert await rules.run_once(conn, n, at(10), CHI) is None  # 18:00 rule not due; nothing else
    # A different rule for the same task during the snooze is held back too.
    cands = await rules.r1_deadlines(conn, at(9, 30), CHI)
    cands[0].rule = "r1:other"
    assert await rules.filter_candidates(conn, cands, at(9, 30), CHI) == []


async def test_free_when_telegram_is_down(conn):
    class Down:
        async def send(self, text, buttons=None):
            raise SendError("NetworkError")

    await add_task(conn, "Today (5)")
    assert await rules.free(conn, Down(), at(14), CHI) == "I couldn't send that, Telegram seems to be down."


async def test_bad_response_action(conn):
    await conn.execute("INSERT INTO suggestions (id, rule, subject_key) VALUES (1, 'r4', 'x')")
    with pytest.raises(ValueError):
        await rules.respond(conn, 1, "explode", at(9), CHI)


async def test_nudge_again_skips_answered_and_handles_taskless(conn):
    n = FakeNotifier()
    h = rules.nudge_again_handler(n)
    await conn.execute("INSERT INTO suggestions (id, rule, subject_key, response, text)"
                       " VALUES (101, 'r2', 'digest:x', 'done', 'old'), (102, 'r2', 'digest:y', 'snoozed', 'Overdue: y')")
    await h(conn, {"payload": {"suggestion_id": 101}}, False, at(9))
    assert n.sent == []
    await h(conn, {"payload": {"suggestion_id": 102}}, False, at(9))
    assert n.sent[0][0] == "Overdue: y"
