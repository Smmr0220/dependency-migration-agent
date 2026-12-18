"""Submit and inspect migration tasks on the maintainer's machine."""

from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field

from ..journal import NeedsReview
from ..runner import model_configuration
from ..submission import TaskSubmission
from .registry import SubmissionKeyInUse, TaskRegistry, service_config


class ResumeRequest(BaseModel):
    attempt: int = Field(ge=1)


def create_app(state_dir: Path, config=None) -> FastAPI:
    registry = TaskRegistry(state_dir)
    settings = model_configuration(config or service_config())
    app = FastAPI(title="CoreCoder migration tasks")

    @app.post("/tasks", status_code=202, responses={
        200: {"description": "Same submission already registered"},
        409: {"description": "Submission key was used for different parameters"},
    })
    def submit(body: TaskSubmission, response: Response,
               key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"\S")]):
        try:
            task, created = registry.register(key, body.model_dump(mode="json"), body.prepare, settings)
        except SubmissionKeyInUse as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        response.status_code = 202 if created else 200
        response.headers["Location"] = f"/tasks/{task['task_id']}"
        return task

    @app.get("/tasks/{task_id}", responses={404: {"description": "Unknown task"}})
    def get_task(task_id: str):
        task = registry.get(task_id)
        if task is None:
            raise HTTPException(404, "Unknown migration task")
        return task

    @app.post("/tasks/{task_id}/resume", responses={
        200: {"description": "Current state returned without enqueueing"},
        202: {"description": "Accepted for another attempt"},
        404: {"description": "Unknown task"}, 409: {"description": "Attempt is newer than the task"},
    })
    def resume(task_id: str, body: ResumeRequest, response: Response):
        try:
            task, queued = registry.resume(task_id, body.attempt)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if task is None:
            raise HTTPException(404, "Unknown migration task")
        response.status_code = 202 if queued else 200
        return task

    @app.get("/tasks/{task_id}/artifacts/{kind}", response_class=Response, responses={
        200: {"description": "Verified final report or patch", "content": {
            "application/json": {"schema": {"type": "object"}}, "text/x-diff": {"schema": {"type": "string"}}}},
        404: {"description": "Unknown task or artifact"}, 409: {"description": "Final artifact unavailable or inconsistent"},
    })
    def download(task_id: str, kind: str):
        try:
            data = registry.artifact(task_id, kind)
        except KeyError as exc:
            raise HTTPException(404, "Unknown task or artifact") from exc
        except NeedsReview as exc:
            raise HTTPException(409, str(exc)) from exc
        name, media = ("summary.json", "application/json") if kind == "report" else ("candidate.patch", "text/x-diff")
        return Response(data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})

    return app
