"""Local-only paired experiments use the same command interpreter as the CLI."""
import sqlite3

from fastapi import Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from ..recovery import lab, panels, schema
from .errors import GuiError


def recovery_routes(app, workspace, session, body):
    root = workspace.data_dir

    async def checked(fn, *args):
        try:
            return await run_in_threadpool(fn, root, *args)
        except (OSError, sqlite3.Error):
            raise GuiError("JOURNAL_UNAVAILABLE", "Check access to this local journal and try again.",
                           status=409) from None
        except (ValueError, RecursionError, TypeError) as error:
            # Restore input is untrusted. Avoid reflecting its content in errors.
            if fn is lab.restore:
                raise GuiError("JOURNAL_RESTORE", "Check the private journal, its separate digest and "
                               "whether a newer copy already exists.", status=409) from None
            message = str(error) if isinstance(error, ValueError) else "Review this investigation action."
            raise GuiError("INVALID_INVESTIGATION", message, status=409) from None

    async def fields(request, names, limit=32_768):
        session(request)
        data = await body(request, limit)
        if data.keys() != set(names.split()):
            raise GuiError("JOURNAL_FIELDS", "Review the information required for this action.", status=409)
        return data

    @app.get("/api/recovery")
    async def index(request: Request):
        session(request)
        return await checked(lab.list_programs)

    @app.get("/api/recovery/example")
    async def example(request: Request):
        session(request)
        return panels.example()

    @app.post("/api/recovery")
    async def start(request: Request):
        data = await fields(request, "spec")
        return await checked(lab.create, data["spec"])

    @app.post("/api/recovery/restore")
    async def restore(request: Request):
        data = await fields(request, "history head", 1_048_576)
        return await checked(lab.restore, schema.encode(data["history"]), data["head"])

    @app.get("/api/recovery/{key}")
    async def get(request: Request, key: str):
        session(request)
        return await checked(lab.get, key)

    @app.post("/api/recovery/{key}")
    async def apply(request: Request, key: str):
        data = await fields(request, "head command")
        return await checked(lab.apply, key, data["head"], data["command"])

    @app.post("/api/recovery/{key}/export")
    async def export(request: Request, key: str):
        data = await fields(request, "head private")
        if data["private"] is not True:
            raise GuiError("PRIVATE_JOURNAL", "Confirm the export of all private evidence and proposals.",
                           status=409)
        raw = await checked(lab.export, key, data["head"])
        return Response(content=raw, media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{key}.json"'})
