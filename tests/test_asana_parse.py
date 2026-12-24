import time

import pytest

from assistant.asana import parse


@pytest.mark.parametrize("name,minutes,trackable", [
    ("Mow back (20)", 20, False),
    ("Mow back (0000000000020)", 20, False),
    ("Mow back (1000000)", 999_999, False),
    ("Research (t " + "9" * 5000 + ")", 999_999, True),
    ("Research (t 000)", None, False),
    ("Research (t 120)", 120, True),
    ("Research (T120)", 120, True),
    ("Call dentist", None, False),
    ("Read ch. (3) notes (15)", 3, False),    # the first one counts, as in the plugin
    ("Read (15) (t 60)", 60, True),           # but a trackable one always does
    ("Spaces ( 20 )", None, False),
    ("Spaces (t 20 )", None, False),
    ("Trackable (t 0) (5)", None, False),
    ("Other digits (²) (٣)", None, False),
    ("Huge (" + "9" * 5000 + ")", 999_999, False),
    ("Broken (0)", None, False),
    ("Weird (abc)", None, False),
])
def test_estimate(name, minutes, trackable):
    assert parse.parse_estimate(name) == parse.Estimate(minutes, trackable)


@pytest.mark.parametrize("text,minutes,repeats,name", [
    ("study (30x2)", 30, 2, "study"),
    ("Study (30X2)", 30, 2, "study"),
    ("study (30 x 2)", None, 1, "study (30 x 2)"),
    ("study (t 60)", None, 1, "study"),
    ("study (2) (10)", 2, 1, "study (10)"),
    ("study (30x2) (5)", 30, 2, "study (5)"),
    ("study (30) (5)", 30, 1, "study (5)"),
    ("study (30)", 30, 1, "study"),
    ("study (30x1)", 30, 1, "study"),
    ("study (30x0)", 30, 1, "study"),      # the plugin counts it once too
    ("study (0x3)", None, 3, "study"),
    ("study", None, 1, "study"),
    ("write 3x5 cards (10)", 10, 1, "write 3x5 cards"),   # only in parentheses
    ("study (30x99999)", 30, 999, "study"),
])
def test_subtask_estimate(text, minutes, repeats, name):
    assert parse.parse_subtask_estimate(text) == (minutes, repeats)
    assert parse.subtask_name(text) == name


def test_only_subtasks_repeat():
    assert parse.parse_estimate("Study (30x2)") == parse.Estimate(None)   # as in the plugin


def test_weights_match_plugin_examples():
    assert parse.weight(20) == 3
    assert parse.weight(5) == 12
    assert parse.weight(60) == 1
    assert parse.chunks(120) == [30, 30, 30, 30]
    # README: Research (t 100) counts once with chunk weights added up: 2x3 + 6 = 12
    assert parse.chunks(100) == [30, 30, 30, 10]
    assert parse.weight(100, trackable=True) == 12
    assert parse.weight(None) == 0


def test_base_name_ignores_estimate_and_case():
    assert parse.base_name("Mow  Back (20)") == parse.base_name("mow back (t 45)") == "mow back"


FULL = """Category: Home
Some notes the plugin leaves alone.

Subtasks:
- [ ] switch (5)
- [x] wash (10)
- [ ] fold (15) (blocked)
- [ ] no estimate

Pick one:
- kitchen
- office
- garage

Early: no
Gap: 3d
"""


def test_full_description():
    d = parse.parse_description(FULL)
    assert d.category == "home"
    assert [s.as_dict() for s in d.subtasks] == [
        {"text": "switch (5)", "minutes": 5, "done": False, "blocked": False, "repeats": 1},
        {"text": "wash (10)", "minutes": 10, "done": True, "blocked": False, "repeats": 1},
        {"text": "fold (15)", "minutes": 15, "done": False, "blocked": True, "repeats": 1},
        {"text": "no estimate", "minutes": None, "done": False, "blocked": False, "repeats": 1},
    ]
    assert d.pick_options == ["kitchen", "office", "garage"]
    assert d.early_ok is False
    assert d.gap_days == 3
    assert not parse.is_blocked(d)


@pytest.mark.parametrize("notes,expected", [
    ("subtasks: \n* [X] a (5)\n- [ ] b", ["a (5)", "b"]),
    ("Subtasks:\n- [ ] a (5)\n\n- [ ] b (5)", ["a (5)"]),                       # a blank line ends the list
    ("Subtasks:\n\n- [ ] a (5)", []),
    ("Subtasks:\n- [ ] a (5)\nNotes\nSubtasks:\n- [ ] b (5)", ["a (5)"]),       # only the first list counts
    ("Subtasks:\n-[ ] a (5)", []), ("Subtasks:\n- [] a (5)", []), ("Subtasks: today\n- [ ] a (5)", []),
    ("Subtasks:\r\n- [ ] a (5)\r\n- [x] b (5)\r", ["a (5)", "b (5)"]),
])
def test_the_list_of_subtasks_is_the_plugins(notes, expected):
    assert [s.text for s in parse.parse_description(notes).subtasks] == expected


def test_empty_description_defaults():
    d = parse.parse_description(None)
    assert d == parse.Description()
    assert d.early_ok is True and d.gap_days is None


def test_pick_list_ends_at_next_key_line():
    d = parse.parse_description("Pick one:\n- a\n- b\nSubtasks:\n- [ ] x (5)")
    assert d.pick_options == ["a", "b"]
    assert [s.text for s in d.subtasks] == ["x (5)"]


def test_first_category_wins_and_odd_lines_ignored():
    d = parse.parse_description("Category: outside\nCategory: home\nGap: soon\nEarly: yes")
    assert d.category == "outside"
    assert d.gap_days is None and d.early_ok is True


@pytest.mark.parametrize("gap,days", [("Gap: 7", 7), ("Gap: 2D", 2), ("Gap: 0d", None), ("Gap: -1d", None)])
def test_gap_values(gap, days):
    assert parse.parse_description(gap).gap_days == days


def test_blocked_when_all_open_subtasks_blocked():
    d = parse.parse_description("Subtasks:\n- [ ] a (5) (blocked)\n- [x] b (5)")
    assert parse.is_blocked(d)


def test_blocked_marker_line():
    assert parse.is_blocked(parse.parse_description("Blocked: yes"))
    assert not parse.is_blocked(parse.parse_description("Blocked: no"))


def test_hostile_input_is_just_text():
    d = parse.parse_description("Category: '; DROP TABLE tasks; --\n" + "x" * 100_000)
    assert d.category == "'; drop table tasks; --"


@pytest.mark.parametrize("line", ["- [ ] a{}b", "- [ ] a{}(blocked)b", "a{}b", "Category: a{}b", "- a{}b", "{}(blocked", "(t{}b"])
@pytest.mark.parametrize("start", ["Subtasks:\n", "Pick one:\n", ""])
def test_a_very_long_line_does_not_hold_everything_up(line, start):
    """100,000 spaces took a minute: the patterns tried every way to split them."""
    notes = start + line.format(" " * 100_000)
    began = time.process_time()
    parse.parse_description(notes)
    parse.tick_subtask(notes, "a")
    parse.parse_estimate(notes)
    assert time.process_time() - began < 0.5
