"""The phone app's calls. docs/web-server.md has the contract."""
from __future__ import annotations

from datetime import timedelta

from psycopg.types.json import Jsonb
from starlette.requests import Request
from starlette.routing import Route

from .. import adding, completion, possible, push, ride, scheduler, views
from ..morning import AsanaDown
from ..questions import Answer, BadAnswer, NoQuestion, NotStarted, Questions
from ..workflows import WORKFLOWS
from . import fields
from .server import ApiError, bad_field, read_json, route

NOT_FOUND = ApiError(404, "not_found", "There's no such question.")
NO_LOAD = ApiError(404, "not_found", "There's no such load, or it's put away.")
SECOND_TAP = timedelta(minutes=5)   # "Start laundry" again so soon, or sent again, isn't about another load
# What completion.NotCompleted's codes mean for a call.
REFUSED = {"unknown": (404, "not_found"), "not_a_block": (400, "bad_field"), "too_late": (409, "too_late")}


def _timer(event: dict) -> dict:
    return {"id": event["payload"]["id"], "label": event["payload"].get("label", "Timer"), "due_at": views.utc(event["due_at"]),
            "waits_for_you": scheduler.HELD in event["payload"]}


class App:
    def __init__(self, questions: Questions, adder: adding.Adder):
        self.questions, self.adder = questions, adder

    async def current(self, request: Request):
        now = request.app.state.now()
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)
            return {"session": await self.questions.sessions.current(conn),
                    "question": await self.questions.current(conn, now)}

    async def question(self, request: Request):
        id, now = self._id(request), request.app.state.now()
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)
            try:
                return await self.questions.get(conn, id, now)
            except NoQuestion:
                raise NOT_FOUND from None

    async def answer(self, request: Request):
        id, now = self._id(request), request.app.state.now()
        data = await read_json(request)
        answer = Answer(id=fields.uuid(data.get("answer_id"), "answer_id"),
                        option=fields.exact(data.get("option"), "option", 20) or "",
                        answered_at=fields.moment(data.get("answered_at"), "answered_at"),
                        gid=fields.gid(data.get("task_gid"), "task_gid"),
                        subtask=fields.exact(data.get("subtask"), "subtask"),
                        text=fields.typed(data.get("text"), "text"),
                        gids=tuple(fields.several(data.get("task_gids"), "task_gids", fields.gid)),
                        change_ids=tuple(fields.several(data.get("change_ids"), "change_ids", fields.uuid)))
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)
            try:
                told = await self.questions.answer_morning(conn, id, answer, now)
                return await self.questions.answer(conn, id, answer, now, told)
            except AsanaDown:
                raise ApiError(503, "asana_down", "Asana isn't answering. Send this again later.") from None
            except NoQuestion:
                raise NOT_FOUND from None
            except BadAnswer as e:
                raise bad_field(str(e)) from None

    async def tasks(self, request: Request):
        now, tz = request.app.state.now(), self.questions.tz
        async with request.app.state.pool.connection() as conn:
            listed = await views.choices(conn, now, tz, running=True)
            return {"day": now.astimezone(tz).date().isoformat(), "tasks": listed,
                    "others": await views.others(conn, now, tz, listed), **await adding.not_there(conn, now)}

    async def add_task(self, request: Request):
        data, now = await read_json(request), request.app.state.now()
        id, name = fields.uuid(data.get("id"), "id"), fields.typed(data.get("name"), "name")
        if name is None:
            raise bad_field("name is needed.")
        minutes = fields.whole(data.get("minutes"), "minutes", 1, 7 * 24 * 60)
        try:
            added = await self.adder.add(id, name, minutes, now)
        except adding.NotAdded as e:
            raise ApiError(409, "not_added", str(e)) from None
        return {"status": "added" if added else "saved"}

    @staticmethod
    def _part(data: dict) -> tuple[str, str | None, int | None]:
        """What's being started or completed: a task, one subtask of it, or one block."""
        gid = fields.gid(data.get("task_gid"), "task_gid")
        if gid is None:
            raise bad_field("task_gid is needed.")
        subtask = fields.exact(data.get("subtask"), "subtask")
        block = fields.whole(data.get("block_minutes"), "block_minutes", 1, 24 * 60)
        if subtask is not None and block is not None:
            raise bad_field("Send subtask or block_minutes, not both.")
        return gid, subtask, block

    async def start(self, request: Request):
        data, now = await read_json(request), request.app.state.now()
        id, at = fields.uuid(data.get("id"), "id"), fields.moment(data.get("started_at"), "started_at")
        part = self._part(data)
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)
            try:
                await self.questions.start(conn, id, *part, at, now)
                return {"question": await self.questions.get(conn, id, now)}
            except NotStarted as e:
                raise ApiError(409, "not_started", str(e)) from None

    async def complete(self, request: Request):
        data, now = await read_json(request), request.app.state.now()
        gid, subtask, block = self._part(data)
        async with request.app.state.pool.connection() as conn:
            saved = await self._try(completion.save(
                conn, id=fields.uuid(data.get("id"), "id"), via="app", gid=gid, subtask=subtask, block_minutes=block,
                completed_at=fields.moment(data.get("completed_at"), "completed_at"), now=now))
            await self.questions.settle(conn, now)   # it may be what you were asked about
            await self.questions.whats_next(conn, now)
        return {"status": saved.status, "undo_until": views.utc(saved.undo_until)}

    async def undo(self, request: Request):
        async with request.app.state.pool.connection() as conn:
            await self._try(completion.undo(conn, self._id(request), request.app.state.now()))
        return {"status": "undone"}

    async def device(self, request: Request):
        data = await read_json(request)
        token = fields.exact(data.get("push_token"), "push_token", 4096)
        if token is None or not token.isascii() or not token.isprintable() or " " in token:
            raise bad_field("push_token must be the phone's Firebase token.")
        version = fields.typed(data.get("app_version"), "app_version", 40)
        async with request.app.state.pool.connection() as conn:
            await push.connect(conn, token, version, request.app.state.now(), *self._kinds(data.get("kinds")))

    @staticmethod
    def _kinds(value) -> list[tuple[str, ...]]:
        """The kinds this version can show, or nothing if it doesn't say. Names we don't know are kept: they do no harm."""
        if value is None:
            return []
        if not isinstance(value, list) or len(value) > 50:
            raise bad_field("kinds must be a list of question kinds.")
        kinds = [fields.exact(k, "kinds", 40) for k in value]
        if None in kinds:
            raise bad_field("kinds must be a list of question kinds.")
        return [tuple(kinds)]

    async def home(self, request: Request):
        data, now = await read_json(request), request.app.state.now()
        at_home, since = data.get("at_home"), fields.moment(data.get("since"), "since")
        if not (at_home is None or isinstance(at_home, bool)):
            raise bad_field("at_home must be true, false or null.")
        async with request.app.state.pool.connection() as conn:
            await possible.told(conn, at_home, since, now)

    async def ride(self, request: Request):
        data, now = await read_json(request), request.app.state.now()
        riding, since = data.get("riding"), fields.moment(data.get("since"), "since")
        if not isinstance(riding, bool):
            raise bad_field("riding must be true or false.")
        async with request.app.state.pool.connection() as conn:
            await ride.told(conn, riding, since, now)

    async def listing(self, request: Request):
        status, now = request.query_params.get("status"), request.app.state.now()
        if status not in ("open", "recent"):
            raise bad_field("status must be open or recent.")
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)
            return {"questions": await self.questions.listing(conn, now, recent=status == "recent")}

    async def start_workflow(self, request: Request):
        kind, now = (await read_json(request)).get("kind"), request.app.state.now()
        if not isinstance(kind, str) or kind not in WORKFLOWS:
            raise bad_field(f"kind must be one of: {', '.join(WORKFLOWS)}.")
        engine = self.questions.workflows
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)   # what you completed a moment ago may have freed it
            async with self.questions.alone(conn):
                started = await engine.begin(conn, kind, now)
            load = await engine.open_one(conn, kind)
            if not started and now - load["started_at"] >= SECOND_TAP:   # so ask what became of the one in it
                await self.questions.about_load(conn, load["id"], now)
            return {"started": started, "workflow": await engine.as_app(conn, load, now)}

    async def about_load(self, request: Request):
        now, id = request.app.state.now(), request.path_params["id"]
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)
            question = await self.questions.about_load(conn, id, now)
            if question is None:
                raise NO_LOAD
            return {"question": await self.questions.get(conn, question, now)}

    async def activity(self, request: Request):
        engine, now = self.questions.workflows, request.app.state.now()
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)
            return {"workflows": [await engine.as_app(conn, w, now) for w in await engine.open_all(conn)],
                    "timers": [_timer(e) for e in await scheduler.pending(conn, kind="timer")]}

    async def start_timer(self, request: Request):
        data, now = await read_json(request), request.app.state.now()
        id = str(fields.uuid(data.get("id"), "id"))
        minutes = fields.whole(data.get("minutes"), "minutes", 1, 7 * 24 * 60)
        if minutes is None:
            raise bad_field("minutes is needed.")
        label = fields.typed(data.get("label"), "label") or "Timer"
        async with request.app.state.pool.connection() as conn:
            from_home = {scheduler.FROM_HOME: True} if await possible.is_home(conn, now) else {}
            await conn.execute(   # sent again because the reply got lost: the first one stands
                "INSERT INTO scheduled_events (kind, due_at, payload) VALUES ('timer', %s, %s)"
                " ON CONFLICT ((payload->>'id')) WHERE kind = 'timer' DO NOTHING",
                (now + timedelta(minutes=minutes), Jsonb({"id": id, "label": label, scheduler.SET_AT: now.isoformat(), **from_home})))
            return {"timer": _timer(await self._timer_event(conn, id))}

    async def cancel_timer(self, request: Request):
        async with request.app.state.pool.connection() as conn:
            event = await self._timer_event(conn, str(self._id(request)))
            if event is None:
                raise ApiError(404, "not_found", "There's no such timer.")
            if event["status"] != "cancelled" and not await scheduler.cancel(conn, event["id"], kind="timer"):
                raise ApiError(409, "too_late", "That timer already went off.")

    @staticmethod
    async def _timer_event(conn, id: str) -> dict | None:
        cur = await conn.execute("SELECT * FROM scheduled_events WHERE kind = 'timer' AND payload->>'id' = %s", (id,))
        return await cur.fetchone()

    @staticmethod
    async def _try(doing):
        try:
            return await doing
        except completion.NotCompleted as e:
            status, code = REFUSED[e.code]
            raise ApiError(status, code, str(e)) from None

    @staticmethod
    def _id(request: Request):
        try:
            return fields.uuid(request.path_params["id"], "id")
        except ApiError:
            raise ApiError(404, "not_found", "There's no such id.") from None


def routes(questions: Questions, adder: adding.Adder) -> list[Route]:
    app = App(questions, adder)
    return [route("GET", "/v1/current", "app", app.current),
            route("GET", "/v1/questions", "app", app.listing),
            route("GET", "/v1/questions/{id}", "app", app.question),
            route("POST", "/v1/questions/{id}/answer", "app", app.answer),
            route("GET", "/v1/tasks", "app", app.tasks),
            route("POST", "/v1/tasks", "app", app.add_task),
            route("POST", "/v1/starts", "app", app.start),
            route("POST", "/v1/completions", "app", app.complete),
            route("DELETE", "/v1/completions/{id}", "app", app.undo),
            route("PUT", "/v1/device", "app", app.device),
            route("PUT", "/v1/home", "app", app.home),
            route("PUT", "/v1/ride", "app", app.ride),
            route("POST", "/v1/workflows", "app", app.start_workflow),
            route("POST", "/v1/workflows/{id:int}/ask", "app", app.about_load),
            route("GET", "/v1/activity", "app", app.activity),
            route("POST", "/v1/timers", "app", app.start_timer),
            route("DELETE", "/v1/timers/{id}", "app", app.cancel_timer)]
