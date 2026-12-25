"""The phone app's calls. docs/web-server.md has the contract."""
from __future__ import annotations

from starlette.requests import Request
from starlette.routing import Route

from ..questions import Answer, BadAnswer, NoQuestion, Questions
from . import fields
from .server import ApiError, bad_field, read_json, route

NOT_FOUND = ApiError(404, "not_found", "There's no such question.")


class App:
    def __init__(self, questions: Questions):
        self.questions = questions

    async def current(self, request: Request):
        now = request.app.state.now()
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)
            return {"session": None, "question": await self.questions.current(conn, now)}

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
                        text=fields.typed(data.get("text"), "text"))
        async with request.app.state.pool.connection() as conn:
            await self.questions.settle(conn, now)
            try:
                return await self.questions.answer(conn, id, answer, now)
            except NoQuestion:
                raise NOT_FOUND from None
            except BadAnswer as e:
                raise bad_field(str(e)) from None

    @staticmethod
    def _id(request: Request):
        try:
            return fields.uuid(request.path_params["id"], "id")
        except ApiError:
            raise NOT_FOUND from None


def routes(questions: Questions) -> list[Route]:
    app = App(questions)
    return [route("GET", "/v1/current", "app", app.current),
            route("GET", "/v1/questions/{id}", "app", app.question),
            route("POST", "/v1/questions/{id}/answer", "app", app.answer)]
