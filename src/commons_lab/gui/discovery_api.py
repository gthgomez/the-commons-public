"""Explicit, draft-scoped acquisition commands. No worker receives these capabilities."""
import base64
import hashlib
import json
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from .. import workbench
from . import plans
from .errors import GuiError
from .intake import sanitize_attachments


def selected(service, key, ids):
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 5 or
            not all(isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)):
        raise ValueError("Choose one to five snapshots.")
    return [service.snapshot(key, identifier) for identifier in ids]


def attachment(snapshot):
    title = " ".join(snapshot["title"].split())[:90]
    return {"name": f'{title} [{snapshot["sha256"]}].txt', "text": snapshot["text"]}


def provenance(snapshot):
    return {"publisher": (snapshot.get("publisher") or "")[:128],
            "study": (snapshot.get("study") or "")[:128],
            "document": hashlib.sha256(snapshot["url"].encode()).hexdigest(),
            "host": (urlsplit(snapshot["url"]).hostname or "")[:128],
            "version": snapshot["raw_sha256"], "effective": (snapshot.get("published") or "")[:128]}


def discovery_routes(app, workspace, session, body):
    path = "/api/drafts/{key}/discovery"

    def service():
        from ..discovery import Discovery
        return Discovery(workspace.data_dir / "discovery.sqlite")

    def history(key):
        workspace.get_draft(key)
        ledger = service()
        return {"brave": ledger.brave_configured(), "runs": ledger.history(key)}

    def recheck(key, prior):
        item = workbench.get(workspace.data_dir, prior)
        draft = workspace.get_draft(key)
        if (item["draft"] != key or item["kind"] != "passages" or draft.get("project_id")
                or item["question"] != draft["question"]):
            raise ValueError("Choose a passage comparison from this draft.")
        known = {(s["sha256"], s["raw_sha256"]) for run in service().history(key)
                 for s in run["snapshots"]}
        if not all((s["sha256"], s["version"]) in known for s in item["sources"]):
            raise ValueError("Source history unavailable.")
        return item

    def execute(key, data):
        draft = workspace.get_draft(key)
        plans.version(draft, data.get("version"))
        ledger = service()
        action = data.get("action")
        if action == "authorize":
            if (set(data) != {"version", "action", "id", "grant", "consent"}
                    or data["consent"] is not True or not isinstance(data["grant"], dict)):
                raise ValueError("Review the exact request before authorizing it.")
            return ledger.run(key, data["id"], data["grant"])
        if action == "cancel":
            ledger.cancel(key, data["id"])
            return {"requested": True}
        records = selected(ledger, key, data.get("ids"))
        if action == "dossier":
            for record in records:
                raw = ledger.raw(key, record["id"])
                if hashlib.sha256(raw).hexdigest() != record["raw_sha256"]:
                    raise ValueError("Original bytes changed.")
                record["raw_base64"] = base64.b64encode(raw).decode("ascii")
            payload = {"schema": "commons-snapshots/1", "sources": records}
            return Response(json.dumps(payload, sort_keys=True), media_type="application/octet-stream",
                            headers={"Content-Disposition": 'attachment; filename="sources.json"'})
        files = sanitize_attachments([attachment(s) for s in records])
        if action == "admit":
            # Existing attachments may include private material. Only append here.
            return workspace.update_draft(key, {"attachments": draft["attachments"] + files}, draft["version"])
        if action == "collective":
            return workspace.collective_create({"question": draft["question"], "evidence": [
                {"title": f["name"], "text": f["text"]} for f in files]})
        if action == "inspect":
            # A local comparison uses just the reviewed selection, never other draft material.
            if prior := data.get("recheck"):
                item = recheck(key, prior)
                if item["question"] != draft["question"] or item["method"] != data.get("method"):
                    raise ValueError("The comparison changed.")
                draft = {**draft, "parent": prior}
            return workbench.create(workspace.data_dir, {**draft, "attachments": files},
                                    {"version": draft["version"], "indices": list(range(len(files))),
                                     "kind": "passages", "method": data.get("method"),
                                     "provenance": [provenance(s) for s in records]})
        raise ValueError("Unknown source action.")

    async def perform(fn, *args):
        try:
            return await run_in_threadpool(fn, *args)
        except (ValueError, KeyError, TypeError, RecursionError):
            raise GuiError("INVALID_DISCOVERY", "Check the source selection, request and text limits. "
                           "Reload saved history before trying again.", status=409) from None

    @app.get(path)
    async def listing(request: Request, key: str):
        session(request)
        return await perform(history, key)

    @app.get(path + "/recheck/{prior}")
    async def previous(request: Request, key: str, prior: str):
        session(request)
        item = await perform(recheck, key, prior)
        return {"question": item["question"], "method": item["method"],
                "previous": [source["name"] for source in item["sources"]]}

    @app.post(path)
    async def command(request: Request, key: str):
        session(request)
        return await perform(execute, key, await body(request, 16384))
