#!/usr/bin/env python3
"""Records what the real assistant answers to every call this app makes.

The app's tests use stand-ins for the assistant. This keeps them honest: the tests read each
recorded reply with the app's own code, and compare the stand-ins with it. Record again when the
assistant's replies change.

    mkdir -p /tmp/replies && cd /tmp/replies        (that server looks for builds in ./updates)
    PYTHONPATH=<active-home-assistant> python -m scripts.dev_server > started.json
    python3 tools/record_replies.py /tmp/replies/started.json /tmp/replies/updates "active-home-assistant <commit>"

Give it an empty database each time (DEV_DATABASE_URL), since what's left of the last run changes the replies.
Run that server with TZ=America/New_York, because the video at the end starts at 2 PM there.

It writes app/src/test/resources/assistant_replies.json. That server has a made-up Asana, so nothing in there is yours.
"""
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "src", "test", "resources", "assistant_replies.json")
KINDS = ["how_long", "pick_chore", "time_up", "nudge", "blocked_by", "after_blocker", "tiny_task", "in_progress",
         "morning", "workflow", "deadline", "timer", "brief", "notice"]


class Assistant:
    def __init__(self, address, keys):
        self.address, self.keys = address, keys
        self.replies = []
        self.seen = {}   # the first open question of each kind

    def send(self, method, path, body=None, key="app"):
        request = urllib.request.Request(self.address + path, method=method,
                                         data=None if body is None else json.dumps(body).encode())
        if key:
            request.add_header("Authorization", f"Bearer {self.keys[key]}")
        try:
            with urllib.request.urlopen(request, timeout=60) as reply:
                status, data = reply.status, reply.read()
        except urllib.error.HTTPError as problem:
            status, data = problem.code, problem.read()
        reply = json.loads(data) if data else None
        for question in ([reply.get("question")] + (reply.get("questions") or [])) if reply else []:
            if question and question["status"] == "open":
                self.seen.setdefault(question["kind"], question)
        return status, reply

    def record(self, call, method, path, body=None):
        """[call] is the same for every call of its kind, whatever ids are in the path."""
        status, reply = self.send(method, path, body)
        self.replies.append({"call": call, "status": status, "reply": reply})
        return reply

    def now(self):
        return datetime.fromisoformat(self.send("GET", "/_dev", key=None)[1]["now"])

    def later(self, minutes):
        self.send("PUT", "/_dev/clock", {"advance_seconds": round(minutes * 60)}, key=None)


def text(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def answer(it, question, option, **more):
    return it.record("POST /v1/questions/{id}/answer", "POST", f"/v1/questions/{question['id']}/answer",
                     {"answer_id": str(uuid.uuid4()), "option": option, "task_gid": None, "subtask": None,
                      "task_gids": [], "change_ids": [], "text": None, "answered_at": text(it.now()), **more})


def make_build(folder):
    """A build to hand out. It's only bytes: the assistant checks its size and SHA-256, not what's in it."""
    data = b"not a real app"
    os.makedirs(os.path.join(folder, "app", "42"), exist_ok=True)
    with open(os.path.join(folder, "app", "42", "app.apk"), "wb") as file:
        file.write(data)
    with open(os.path.join(folder, "app", "42", "build.json"), "w") as file:
        json.dump({"version": 42, "commit": "0" * 40, "needs_contract": 1, "size": len(data),
                   "sha256": hashlib.sha256(data).hexdigest()}, file)


def main():
    with open(sys.argv[1]) as file:
        started = json.loads(file.readline())
    make_build(sys.argv[2])
    it = Assistant(started["address"], started["keys"])

    it.record("PUT /v1/device", "PUT", "/v1/device", {"push_token": "token", "app_version": "1.0.7", "kinds": KINDS})
    # A day at noon, so nothing is held back for quiet hours.
    home = it.now()
    it.later(((17 - home.hour) % 24) * 60 - home.minute)
    # That can be the next day, and yesterday's tasks aren't suggested any more.
    today = it.now().date().isoformat()
    it.send("PUT", "/_dev/asana", {"tasks": [
        {"gid": task["gid"], "due_on": today} for task in it.send("GET", "/_dev", key=None)[1]["asana_tasks"]]}, key=None)
    it.record("GET /v1/updates/app", "GET", "/v1/updates/app?have=41")
    it.record("GET /v1/updates/app", "GET", "/v1/updates/app?have=42")
    it.record("GET /v1/status", "GET", "/v1/status")
    it.record("PUT /v1/settings", "PUT", "/v1/settings", {"quiet_hours": {"start": "23:00", "end": "08:00"}})
    it.record("PUT /v1/settings", "PUT", "/v1/settings", {"nudge_engine": "rules"})
    it.record("PUT /v1/settings", "PUT", "/v1/settings", {"updates": "paused"})
    it.record("PUT /v1/settings", "PUT", "/v1/settings", {"updates": "on"})
    it.record("PUT /v1/rest", "PUT", "/v1/rest", {"minutes": 60})
    it.record("GET /v1/status", "GET", "/v1/status")
    it.record("PUT /v1/rest", "PUT", "/v1/rest", {"minutes": 0})
    it.record("POST /v1/sync", "POST", "/v1/sync", {})
    it.record("GET /v1/tasks", "GET", "/v1/tasks")
    it.record("GET /v1/activity", "GET", "/v1/activity")
    it.record("GET /v1/current", "GET", "/v1/current")

    free = it.record("POST /v1/free", "POST", "/v1/free", {})["question"]
    it.record("GET /v1/questions/{id}", "GET", f"/v1/questions/{free['id']}")
    blocked = answer(it, free, "not_this")["question"]
    answer(it, free, "not_this")
    if blocked:
        answer(it, blocked, "other")   # with nothing named, which it can't use
        answer(it, blocked, "hungry")
    it.record("GET /v1/questions/{id}", "GET", f"/v1/questions/{uuid.uuid4()}")

    it.record("POST /v1/workflows", "POST", "/v1/workflows", {"kind": "laundry"})
    it.record("POST /v1/workflows", "POST", "/v1/workflows", {"kind": "laundry"})
    load = it.record("GET /v1/activity", "GET", "/v1/activity")["workflows"][0]["id"]
    early = it.record("POST /v1/workflows/{id}/ask", "POST", f"/v1/workflows/{load}/ask", {})["question"]
    answer(it, early, "dismiss")
    it.record("POST /v1/workflows/{id}/ask", "POST", "/v1/workflows/999/ask", {})
    timers = [str(uuid.uuid4()) for _ in range(2)]
    for id in timers:
        it.record("POST /v1/timers", "POST", "/v1/timers", {"id": id, "minutes": 20, "label": "Water"})
    it.record("GET /v1/activity", "GET", "/v1/activity")
    it.record("DELETE /v1/timers/{id}", "DELETE", f"/v1/timers/{timers[0]}")
    it.later(20.5)
    it.record("DELETE /v1/timers/{id}", "DELETE", f"/v1/timers/{timers[1]}")

    tasks = it.send("GET", "/v1/tasks")[1]["tasks"]
    done = tasks[-1]
    completion = {"id": str(uuid.uuid4()), "task_gid": done["gid"], "subtask": done["pick"]["subtask"],
                  "block_minutes": done["pick"]["block_minutes"], "completed_at": text(it.now())}
    it.record("POST /v1/completions", "POST", "/v1/completions", completion)
    it.record("DELETE /v1/completions/{id}", "DELETE", f"/v1/completions/{completion['id']}")
    completion["id"] = str(uuid.uuid4())
    it.record("POST /v1/completions", "POST", "/v1/completions", completion)
    it.later(2)
    it.record("DELETE /v1/completions/{id}", "DELETE", f"/v1/completions/{completion['id']}")
    it.record("POST /v1/completions", "POST", "/v1/completions", {**completion, "id": str(uuid.uuid4())})

    # Home or out, and a task you start by yourself, until it asks whether you're still on it.
    for at_home in (True, False, None):
        it.record("PUT /v1/home", "PUT", "/v1/home", {"at_home": at_home, "since": text(it.now())})

    def start(gid, pick):
        return it.record("POST /v1/starts", "POST", "/v1/starts", {
            "id": str(uuid.uuid4()), "task_gid": gid, "subtask": pick["subtask"], "block_minutes": pick["block_minutes"],
            "started_at": text(it.now())}).get("question")

    ready = [t for t in it.send("GET", "/v1/tasks")[1]["tasks"] if t["can_start"]]
    part = next(t for t in ready if t["pick"]["subtask"])
    answer(it, start(part["gid"], part["pick"]), "stop")
    short = min(ready, key=lambda t: t["pick"]["minutes"])
    doing = start(short["gid"], short["pick"])
    start("404", {"subtask": None, "block_minutes": None})
    it.later(short["pick"]["minutes"] * 1.5 + 6)
    (still,) = [q for q in it.send("GET", "/v1/questions?status=open")[1]["questions"] if q["kind"] == "in_progress"]
    assert still["id"] != doing["id"], "It didn't ask whether you're still on it."
    it.record("GET /v1/questions/{id}", "GET", f"/v1/questions/{still['id']}")
    answer(it, answer(it, still, "going")["question"], "stop")

    # A game, from "How long?" to the ring and what's in the way.
    run, since = str(uuid.uuid4()), it.now()

    def playing(seq):
        status, reply = it.send("POST", "/v1/state", {
            "run_id": run, "seq": seq, "sent_at": text(it.now()),
            "front": {"kind": "game", "name": "A game", "since": text(since)}}, key="watcher")
        assert status == 200, reply

    playing(1)
    it.later(0.5)
    playing(2)
    before, following, answered = None, None, set()
    for step in range(3, 200):
        status, current = it.send("GET", "/v1/current")
        now = (current["session"] and current["session"]["state"], current["question"] and current["question"]["id"])
        if now != before:   # only what's new
            it.replies.append({"call": "GET /v1/current", "status": status, "reply": current})
            before = now
        asked = following or current["question"]   # a reminder can hide a quiet one
        following = None
        if asked and asked["session_id"]:
            option, more = {"how_long": "60", "time_up": "not_this", "blocked_by": "shower", "in_progress": "done",
                            "after_blocker": "now"}.get(asked["kind"], "ok"), {}
            if asked["kind"] == "pick_chore":
                option, more = "task", {"task_gid": asked["tasks"][0]["gid"], "subtask": asked["tasks"][0]["pick"]["subtask"]}
            if asked["kind"] == "in_progress" and "in_progress" in answered and "after_blocker" in answered:
                option = "completed"
            if asked["kind"] == "how_long" and answered:
                break
            answered.add(asked["kind"])
            following = answer(it, asked, option, **more)["question"]
            continue
        it.later(1)
        playing(step)

    it.later(30)   # the game is over
    # Too tired, so it offers something tiny.
    it.send("PUT", "/_dev/asana", {"tasks": [
        {"gid": gid, "name": name, "due_on": it.now().date().isoformat()}
        for gid, name in [("90", "Take out the trash (5)"), ("91", "Water the plants (3)")]]}, key=None)
    free = it.record("POST /v1/free", "POST", "/v1/free", {})["question"]
    tiny = answer(it, answer(it, free, "not_this")["question"], "tired")["question"]
    if tiny:
        answer(it, tiny, "no")
    # Closing one without an answer. Nothing follows from it.
    free = it.send("POST", "/v1/free", {})[1]["question"]
    assert answer(it, answer(it, free, "not_this")["question"], "dismiss")["question"] is None

    # Asana refuses something you completed, so it says so.
    left = it.send("GET", "/v1/tasks")[1]["tasks"][0]
    it.send("PUT", "/_dev/asana", {"status": 403}, key=None)
    it.record("POST /v1/completions", "POST", "/v1/completions", {
        "id": str(uuid.uuid4()), "task_gid": left["gid"], "subtask": left["pick"]["subtask"],
        "block_minutes": left["pick"]["block_minutes"], "completed_at": text(it.now())})
    it.later(1)
    it.send("GET", "/v1/questions?status=open")
    it.send("PUT", "/_dev/asana", {"status": 200}, key=None)

    # A day and a half with far too much to do, for the kinds that come at their own time.
    day = (it.now() + timedelta(days=1)).date().isoformat()
    it.send("PUT", "/_dev/asana", {"tasks": [
        {"gid": str(100 + n), "name": f"Big job {n} (180)", "due_on": day} for n in range(6)]
        + [{"gid": "95", "name": "Return the library books (20)", "due_on": day, "due_at": f"{day}T21:00:00.000Z"}]}, key=None)
    seen, asked = it.seen, False
    for _ in range(80):
        it.later(30)
        for question in it.send("GET", "/v1/questions?status=open")[1]["questions"]:
            if question["kind"] == "morning" and not asked:
                asked = True
                if "move" in [option["id"] for option in question["options"]] and question["tasks"]:
                    answer(it, question, "move", task_gids=[question["tasks"][0]["gid"]])
    listed = {q["kind"]: q for q in it.send("GET", "/v1/questions?status=recent")[1]["questions"]}
    # One of each kind is enough.
    it.replies.append({"call": "GET /v1/questions?status=open", "status": 200, "reply": {"questions": list(seen.values())}})
    it.replies.append({"call": "GET /v1/questions?status=recent", "status": 200, "reply": {"questions": list(listed.values())}})
    it.record("GET /v1/status", "GET", "/v1/status")
    # A blocked task, one with no estimate and a late one.
    today = date.fromisoformat(it.send("GET", "/v1/tasks")[1]["day"])
    before = today - timedelta(days=1)
    it.send("PUT", "/_dev/asana", {"tasks": [
        {"gid": "92", "name": "Hang the shelf (45)", "notes": "Blocked: yes", "due_on": before.isoformat()},
        {"gid": "93", "name": "Call mom", "due_on": today.isoformat()},
        {"gid": "94", "name": "Pay rent (10)", "due_on": before.isoformat()}]}, key=None)
    # Moved to today: what's still past due isn't listed at all.
    it.send("PUT", "/_dev/asana", {"tasks": [{"gid": gid, "due_on": today.isoformat()} for gid in ("92", "94")]}, key=None)
    it.record("GET /v1/tasks", "GET", "/v1/tasks")

    # Adding a task: Asana takes it, refuses it, and can't be reached.
    def add(name, minutes):
        it.record("POST /v1/tasks", "POST", "/v1/tasks", {"id": str(uuid.uuid4()), "name": name, "minutes": minutes})

    add("Vacuum", 15)
    it.send("PUT", "/_dev/asana", {"status": 403}, key=None)
    add("Mow the lawn", 45)
    it.send("PUT", "/_dev/asana", {"status": 503}, key=None)
    add("Sweep the porch", 10)
    add("Call the plumber", None)
    it.record("GET /v1/tasks", "GET", "/v1/tasks")
    it.send("PUT", "/_dev/asana", {"status": 200}, key=None)

    kinds = sorted({*seen, *listed})
    it.replies = [reply for n, reply in enumerate(it.replies) if reply not in it.replies[:n]]

    # A video in the tab you're in. After 15 minutes it asks, and you say that you're working. It asks
    # again after an hour, and then you say how long. These stay in order, repeats included.
    it.later(((19 - it.now().hour) % 24) * 60)   # the middle of the day in New York
    run, since = str(uuid.uuid4()), it.now()

    def watching(seq):
        status, reply = it.send("POST", "/v1/state", {
            "run_id": run, "seq": seq, "sent_at": text(it.now()),
            "front": {"kind": "browser", "site": "youtube.com", "since": text(since)},
            "playing": [{"site": "youtube.com", "in_front": True, "since": text(since)}],
            "idle_seconds": round((it.now() - since).total_seconds())}, key="watcher")
        assert status == 200, reply

    answers = ["working", "60"]
    for seq in range(1, 120):
        watching(seq)
        status, current = it.send("GET", "/v1/current")
        asked = current["question"]
        if asked and asked["kind"] == "how_long":
            it.replies.append({"call": "GET /v1/current", "status": status, "reply": current})
            answer(it, asked, answers.pop(0))
            it.record("GET /v1/current", "GET", "/v1/current")
            if not answers:
                break
        it.later(1)
    assert not answers, "The video wasn't asked about twice."
    with open(OUT, "w") as file:
        json.dump({"recorded_from": sys.argv[3], "replies": it.replies}, file, indent=1)
        file.write("\n")
    print(f"{len(it.replies)} replies, with these kinds of question: {', '.join(kinds)}")
    print("Not seen:", ", ".join(sorted(set(KINDS) - set(kinds))) or "none")


if __name__ == "__main__":
    main()
