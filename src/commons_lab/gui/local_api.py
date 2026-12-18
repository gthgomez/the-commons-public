"""Session-protected commands for inspected local material and portable results."""
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from .. import planning, workbench as wb
from ..research_sources import inspect_local
from . import plans
from .errors import GuiError


def local_routes(app, workspace, session, body):
    root = workspace.data_dir

    async def perform(fn, *args):
        try:
            return await run_in_threadpool(fn, *args)
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise GuiError("INVALID_LOCAL", str(exc) if isinstance(exc, ValueError)
                           else "Review the selected inputs and method.", status=409) from None

    def inputs(key):
        draft = workspace.get_draft(key)
        results = []
        for item in draft["attachments"]:
            try:
                results.append(inspect_local(item))
            except ValueError as exc:
                results.append({"name": item["name"], "error": str(exc)})
        return {"version": draft["version"], "files": results, "research_digest": workspace.research_review(draft),
                "attempts": planning.history(root, key)}

    @app.get("/api/drafts/{key}/inputs")
    async def preview(request: Request, key: str):
        session(request)
        return await perform(inputs, key)

    def create(key, data):
        with plans.editing(workspace, key):
            draft = workspace.get_draft(key)
            plans.version(draft, data.get("version"))
            data["_history"] = planning.history(root, key)
            return wb.create(root, draft, data)

    @app.post("/api/drafts/{key}/local")
    async def start(request: Request, key: str):
        session(request)
        return await perform(create, key, await body(request, 32768))

    @app.get("/api/local")
    async def local_list(request: Request, q: str = "", offset: int = 0):
        session(request)
        if offset < 0 or len(q) > 200:
            raise GuiError("INVALID_QUERY", "Use a shorter search or a valid page.")
        return await perform(wb.list_local, root, q, offset)

    @app.get("/api/local/{key}")
    async def get(request: Request, key: str):
        session(request)
        return await perform(wb.get, root, key)

    @app.get("/api/local/{key}/branches")
    async def related(request: Request, key: str):
        session(request)
        return await perform(wb.related, root, key)

    @app.delete("/api/local/{key}")
    async def remove(request: Request, key: str):
        session(request)
        data = await body(request, 4096)
        if data.get("confirm") is not True:
            raise GuiError("DELETE_CONFIRMATION", "Confirm removal of the reviewed local result.")
        return await perform(workspace.remove_local, key, data.get("digest"))

    @app.post("/api/local/{key}")
    async def act(request: Request, key: str):
        session(request)
        command = await body(request, 4096)
        return await perform(wb.act, root, key, command.get("action"), command.get("version"), command.get("digest"))

    def download(content, name):
        return Response(content=content, media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/local/{key}/brief")
    async def brief(request: Request, key: str):
        session(request)
        return download(wb.brief(await perform(wb.get, root, key)), "research-brief.md")

    @app.post("/api/local/{key}/dossier")
    async def dossier(request: Request, key: str):
        session(request)
        data = await body(request, 4096)
        item = await perform(wb.get, root, key)
        if data.get("allow_raw") is not True or item["digest"] != data.get("digest"):
            raise GuiError("EXPORT_RIGHTS", "Review and permit this exact source export.")
        return download(await perform(wb.dossier, item), "research-dossier.zip")

    def snapshot():
        from .backup import backup
        with TemporaryDirectory() as folder:
            path = Path(folder) / "private.zip"
            backup(root, path)
            return path.read_bytes()

    @app.post("/api/private-backup")
    async def backup_all(request: Request):
        session(request)
        if (await body(request, 4096)).get("private") is not True:
            raise GuiError("PRIVATE_BACKUP", "Confirm this is a private backup of the entire workspace.")
        return download(await perform(snapshot), "commons-private.zip")
