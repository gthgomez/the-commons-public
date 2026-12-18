"""Same-origin local HTTP/SSE adapter for the Commons workspace."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path
import secrets
import time
from tempfile import SpooledTemporaryFile

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .. import strict_json
from . import APP_NAME, APP_VERSION
from .errors import GuiError
from .security import (
    SECURITY_HEADERS, SessionStore, clear_cookie_header, cookie_header, csrf_matches,
    parse_cookie, RateLimiter,
)

LOGGER = logging.getLogger("commons.gui")
MAX_JSON_BODY = 1_048_576


def create_app(workspace, *, allowed_hosts, allowed_origins, control_token=None,
               shutdown=None, static_dir=None, secure_cookie=False, bootstrap_limit=20):
    @asynccontextmanager
    async def lifespan(_app):
        try:
            workspace.ensure_samples()
        except GuiError as exc:
            LOGGER.warning("sample workspace unavailable: %s", exc.code)
        yield
        workspace.shutdown()

    app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    sessions = SessionStore(workspace.instance["id"])
    limiter = RateLimiter(limit=max(1, int(bootstrap_limit)), window=60)
    token = control_token or secrets.token_urlsafe(32)
    static = Path(static_dir) if static_dir else Path(__file__).resolve().parent / "static"
    started = time.time()
    app.state.workspace = workspace
    app.state.sessions = sessions
    app.state.control_token = token
    app.state.allowed_hosts = set(allowed_hosts)
    app.state.allowed_origins = set(allowed_origins)
    app.state.shutdown_callback = shutdown
    app.state.server = None

    def headers(extra=None):
        value = dict(SECURITY_HEADERS)
        value["X-Commons-Instance"] = workspace.instance["id"]
        value["Cache-Control"] = "no-store"
        if extra:
            value.update(extra)
        return value

    def error(code, message, status=400, details=None):
        payload = {"error": {"code": code, "message": message}}
        if details is not None:
            payload["error"]["details"] = details
        return JSONResponse(payload, status_code=status, headers=headers())

    def session_from(request):
        sid = parse_cookie(request.headers.get("cookie"))
        session = sessions.get(sid)
        if session is None:
            raise GuiError("AUTH_REQUIRED", "The local session expired. Reopen The Commons.", status=401)
        return session

    async def json_body(request, limit=MAX_JSON_BODY):
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > limit:
            raise GuiError("BODY_TOO_LARGE", "The request body is too large.", status=413)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > limit:
                raise GuiError("BODY_TOO_LARGE", "The request body is too large.", status=413)
            raw.extend(chunk)
        if not raw:
            return {}
        try:
            value = strict_json.loads(raw)
        except (ValueError, UnicodeError):
            raise GuiError("INVALID_JSON", "The request body is not valid JSON.")
        if not isinstance(value, dict):
            raise GuiError("INVALID_JSON", "The request body must be an object.")
        return value

    @app.middleware("http")
    async def guard(request: Request, call_next):
        request_id = secrets.token_hex(8)
        request.state.request_id = request_id
        host = request.headers.get("host", "")
        if host not in app.state.allowed_hosts:
            return error("HOST_REJECTED", "This host is not allowed for the local workspace.", 421)
        path = request.url.path
        method = request.method.upper()
        if method not in {"GET", "HEAD", "OPTIONS"} and not path.startswith("/api/control/"):
            if path != "/api/session/bootstrap":
                origin = request.headers.get("origin")
                if origin not in app.state.allowed_origins:
                    return error("ORIGIN_REJECTED", "Cross-origin mutations are not allowed.", 403)
                try:
                    session = session_from(request)
                except GuiError as exc:
                    return error(exc.code, exc.message, exc.status)
                if not csrf_matches(session, request.headers.get("x-commons-csrf")):
                    return error("CSRF_REJECTED", "The request did not carry the session token.", 403)
                request.state.session = session
            else:
                if not limiter.allow(request.client.host if request.client else "local"):
                    return error("RATE_LIMITED", "Too many bootstrap attempts. Try again shortly.", 429)
        if method == "OPTIONS":
            return error("METHOD_NOT_ALLOWED", "CORS preflight is not supported.", 405)
        length = request.headers.get("content-length")
        if length and length.isdigit():
            maximum = 128 * 1024 * 1024 + 4096 if path == "/api/archives" else MAX_JSON_BODY
            if int(length) > maximum:
                return error("BODY_TOO_LARGE", "The request body is too large.", 413)
        response = await call_next(request)
        for key, value in headers().items():
            response.headers[key] = value
        response.headers["X-Commons-Request"] = request_id
        return response

    @app.exception_handler(GuiError)
    async def gui_error(_request, exc: GuiError):
        return JSONResponse(exc.payload(), status_code=exc.status, headers=headers())

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        request_id = getattr(request.state, "request_id", "-")
        LOGGER.error("request %s failed: %s", request_id, type(exc).__name__)
        return error("INTERNAL", "The local workspace hit an unexpected error. See diagnostics.", 500,
                     {"request_id": request_id})

    # ------------------------------------------------------------- lifecycle
    @app.post("/api/session/bootstrap")
    async def bootstrap(request: Request):
        body = await json_body(request, 16_384)
        session = sessions.exchange(body.get("token"))
        if session is None:
            return error("BOOTSTRAP_REJECTED", "This one-time launch link is invalid or expired.", 401)
        response = JSONResponse({
            "csrf": session.csrf,
            "instance_id": workspace.instance["id"],
            "expires_at": session.expires_at.isoformat(),
            "app_version": APP_VERSION,
        }, headers=headers())
        response.headers["Set-Cookie"] = cookie_header(session, secure=secure_cookie)
        return response

    @app.get("/api/session")
    async def session_info(request: Request):
        session = session_from(request)
        return {"csrf": session.csrf, "instance_id": workspace.instance["id"],
                "expires_at": session.expires_at.isoformat(), "app_version": APP_VERSION}

    @app.post("/api/session/logout")
    async def logout(request: Request):
        session = session_from(request)
        sessions.revoke(session.id)
        response = JSONResponse({"logged_out": True}, headers=headers())
        response.headers["Set-Cookie"] = clear_cookie_header()
        return response

    # ----------------------------------------------------------------- control
    def control_ok(request):
        supplied = request.headers.get("x-commons-control", "")
        return bool(supplied and supplied.isascii() and secrets.compare_digest(supplied, token))

    @app.post("/api/control/bootstrap")
    async def control_bootstrap(request: Request):
        if not control_ok(request):
            return error("CONTROL_REJECTED", "The local control token is invalid.", 403)
        value = sessions.issue_bootstrap()
        host = request.headers.get("host")
        return {"token": value, "url": f"http://{host}/#bootstrap={value}",
                "expires_in": 300}

    @app.get("/api/control/status")
    async def control_status(request: Request):
        if not control_ok(request):
            return error("CONTROL_REJECTED", "The local control token is invalid.", 403)
        return {"app": APP_NAME, "version": APP_VERSION, "pid": __import__("os").getpid(),
                "instance_id": workspace.instance["id"],
                "uptime_seconds": int(time.time() - started),
                "data_dir": str(workspace.data_dir)}

    @app.post("/api/control/shutdown")
    async def control_shutdown(request: Request):
        if not control_ok(request):
            return error("CONTROL_REJECTED", "The local control token is invalid.", 403)
        callback = app.state.shutdown_callback
        if callback:
            asyncio.get_event_loop().call_later(0.1, callback)
        return {"stopping": True}

    # ------------------------------------------------------------------ status
    @app.get("/api/status")
    async def status(request: Request):
        session = session_from(request)
        try:
            await run_in_threadpool(workspace.ensure_samples)
            demo_error = None
        except GuiError as exc:
            demo_error = exc.message
        provider = await run_in_threadpool(workspace.provider_status)
        return {
            "app": APP_NAME,
            "version": APP_VERSION,
            "instance_id": workspace.instance["id"],
            "data_dir": str(workspace.data_dir),
            "provider": provider,
            "demo_available": workspace._demo_path().is_file(),
            "demo_error": demo_error,
            "capabilities": {
                "live_dispatch": True,
                "collective_live": True,
                "intent_first": True,
                "model_discovery": True,
                "public_web_retrieval": False,
                "text_attachments": True,
                "remote_access": False,
                "export": True,
                "restore": True,
            },
            "security": {
                "loopback_only": True,
                "session_expires_at": session.expires_at.isoformat(),
            },
        }

    @app.get("/api/providers")
    async def providers(request: Request):
        session_from(request)
        return await run_in_threadpool(workspace.provider_status)

    @app.get("/api/models")
    async def models(request: Request):
        session_from(request)
        force = request.query_params.get("refresh") == "1"
        return await run_in_threadpool(workspace.model_catalog, force=force)

    @app.post("/api/providers/profile")
    async def provider_profile(request: Request):
        session_from(request)
        return workspace.create_isolated_profile()

    @app.put("/api/settings")
    async def settings(request: Request):
        session_from(request)
        body = await json_body(request, 32_768)
        return workspace.update_settings(body)

    @app.post("/api/providers/preflight")
    async def provider_preflight(request: Request):
        session_from(request)
        body = await json_body(request, 16_384)
        draft_id = body.get("draft_id")
        if not isinstance(draft_id, str):
            raise GuiError("INVALID_REQUEST", "A draft identity is required.")
        return await run_in_threadpool(workspace.preflight_draft, draft_id)

    @app.post("/api/providers/check")
    async def provider_check(request: Request):
        session_from(request)
        return await run_in_threadpool(workspace.check_provider)

    @app.post("/api/providers/login")
    async def provider_login(request: Request):
        session_from(request)
        return await run_in_threadpool(workspace.start_login)

    @app.get("/api/providers/login/{login_id}")
    async def provider_login_status(request: Request, login_id: str):
        session_from(request)
        return workspace.login_status(login_id)

    @app.delete("/api/providers/login/{login_id}")
    async def provider_login_cancel(request: Request, login_id: str):
        session_from(request)
        return workspace.cancel_login(login_id)

    from .discovery_api import discovery_routes
    discovery_routes(app, workspace, session_from, json_body)
    from .local_api import local_routes
    local_routes(app, workspace, session_from, json_body)
    from .recovery_api import recovery_routes
    recovery_routes(app, workspace, session_from, json_body)
    # ------------------------------------------------------------------ drafts
    @app.get("/api/drafts")
    async def list_drafts(request: Request):
        session_from(request)
        fields = ("id", "title", "updated_at", "project_id", "version", "plan_status")
        return {"drafts": [{k: d.get(k) for k in fields} for d in workspace.list_drafts()]}

    @app.post("/api/drafts")
    async def create_draft(request: Request):
        session_from(request)
        body = await json_body(request, 262_144)
        draft = await run_in_threadpool(
            workspace.create_draft,
            body.get("question"), title=body.get("title"), parent=body.get("parent"),
            mode=body.get("mode", "live"), depth=body.get("depth", "deep"),
            attachments=body.get("attachments"),
            planning_authorized=False,
        )
        if body.get("preview_local") is True:
            return await run_in_threadpool(workspace.generate_draft_plan, draft["id"],
                                           expected_version=draft["version"], use_provisional=True)
        return draft

    @app.get("/api/drafts/{draft_id}")
    async def get_draft(request: Request, draft_id: str):
        session_from(request)
        return workspace.get_draft(draft_id)

    @app.patch("/api/drafts/{draft_id}")
    async def patch_draft(request: Request, draft_id: str):
        session_from(request)
        body = await json_body(request, 1_048_576)
        expected = body.pop("version", None)
        return workspace.update_draft(draft_id, body, expected)

    @app.delete("/api/drafts/{draft_id}")
    async def delete_draft(request: Request, draft_id: str):
        session_from(request)
        return workspace.delete_draft(draft_id, (await json_body(request, 1024)).get("version"))

    @app.post("/api/drafts/{draft_id}/review")
    async def draft_review(request: Request, draft_id: str):
        session_from(request)
        body = await json_body(request, 32_768)
        return workspace.planning_preview(draft_id, body.get("version"), body.get("refine"))

    @app.post("/api/drafts/{draft_id}/plan")
    async def draft_plan(request: Request, draft_id: str):
        session_from(request)
        body = await json_body(request, 32_768)
        return await run_in_threadpool(
            workspace.generate_draft_plan, draft_id,
            expected_version=body.get("version"), refine=body.get("refine"), grant=body.get("grant"),
            depth=body.get("depth"), use_provisional=body.get("provisional") is True,
        )

    @app.post("/api/drafts/{draft_id}/launch")
    async def draft_launch(request: Request, draft_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        return await run_in_threadpool(
            workspace.launch_draft, draft_id, body.get("version"), body.get("consent"),
        )

    @app.post("/api/drafts/{draft_id}/preflight")
    async def draft_preflight(request: Request, draft_id: str):
        session_from(request)
        return await run_in_threadpool(workspace.preflight_draft, draft_id)

    @app.post("/api/drafts/{draft_id}/approve")
    async def draft_approve(request: Request, draft_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        expected = body.get("version")
        confirmations = body.get("confirmations")
        return workspace.approve_draft(draft_id, expected, confirmations)

    @app.post("/api/drafts/{draft_id}/start")
    async def draft_start(request: Request, draft_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        return workspace.start_draft(draft_id, body.get("version"))

    # ---------------------------------------------------------------- projects
    @app.get("/api/projects")
    async def projects(request: Request, offset: int = 0, limit: int = 50):
        session_from(request)
        from .library import query
        return await run_in_threadpool(query, workspace, None, offset, limit)

    @app.get("/api/projects/{project_id}")
    async def project(request: Request, project_id: str):
        session_from(request)
        return workspace.snapshot(project_id)

    @app.get("/api/projects/{project_id}/report")
    async def report(request: Request, project_id: str):
        session_from(request)
        return await run_in_threadpool(workspace.project_report, project_id)

    @app.get("/api/projects/{project_id}/dossier")
    async def dossier(request: Request, project_id: str):
        session_from(request)
        data = await run_in_threadpool(workspace.project_dossier, project_id)
        return Response(content=data, media_type="text/markdown; charset=utf-8", headers={
            **headers(), "Content-Disposition": f'attachment; filename="{project_id}.dossier.md"',
        })

    @app.get("/api/projects/{project_id}/replication")
    async def replication(request: Request, project_id: str):
        session_from(request)
        data = await run_in_threadpool(workspace.project_replication_packet, project_id)
        return JSONResponse(data, headers={
            **headers(),
            "Content-Disposition": f'attachment; filename="{project_id}.replication.json"',
        })

    @app.get("/api/projects/{project_id}/events")
    async def events(request: Request, project_id: str, after: int = 0, limit: int = 500):
        session_from(request)
        return workspace.project_events(project_id, after, limit)

    @app.get("/api/projects/{project_id}/sources/{source_id}")
    async def source(request: Request, project_id: str, source_id: str):
        session_from(request)
        return workspace.source_detail(project_id, source_id)

    @app.post("/api/projects/{project_id}/preflight")
    async def project_preflight(request: Request, project_id: str):
        session_from(request)
        return await run_in_threadpool(workspace.project_preflight, project_id)

    @app.post("/api/projects/{project_id}/runs")
    async def start_run(request: Request, project_id: str):
        session_from(request)
        key = request.headers.get("idempotency-key")
        if key is not None and (not key or len(key) > 128):
            raise GuiError("INVALID_IDEMPOTENCY_KEY", "The idempotency key is invalid.")
        return workspace.start_run(project_id, key)

    @app.get("/api/projects/{project_id}/run")
    async def current_run(request: Request, project_id: str):
        session_from(request)
        return {"run": workspace.current_run(project_id)}

    @app.post("/api/projects/{project_id}/pause")
    async def pause(request: Request, project_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        return workspace.pause_project(project_id, str(body.get("reason") or "Pause requested")[:500])

    @app.post("/api/projects/{project_id}/resume")
    async def resume(request: Request, project_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        return workspace.resume_project(project_id, str(body.get("reason") or "Resume requested")[:500])

    @app.post("/api/projects/{project_id}/stop")
    async def stop(request: Request, project_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        return workspace.stop_project(project_id, str(body.get("reason") or "Stop requested")[:500])

    @app.post("/api/projects/{project_id}/reconcile")
    async def reconcile(request: Request, project_id: str):
        session_from(request)
        return await run_in_threadpool(workspace.reconcile_now, project_id)

    @app.post("/api/projects/{project_id}/verify")
    async def verify(request: Request, project_id: str):
        session_from(request)
        return await run_in_threadpool(workspace.verify_project, project_id)

    @app.get("/api/projects/{project_id}/export")
    async def export(request: Request, project_id: str):
        session_from(request)
        data, name, manifest = await run_in_threadpool(workspace.export_archive_bytes, project_id)
        return Response(content=data, media_type="application/zip", headers={
            **headers(), "Content-Disposition": f'attachment; filename="{name}"',
            "X-Commons-Manifest": json.dumps(manifest, sort_keys=True),
        })

    @app.get("/api/search")
    async def search(request: Request, q: str = "", offset: int = 0):
        session_from(request)
        from .library import query
        return await run_in_threadpool(query, workspace, q, offset)

    @app.get("/api/collective")
    async def collective(request: Request):
        session_from(request)
        return await run_in_threadpool(workspace.collective_overview)

    @app.post("/api/collective")
    async def collective_create(request: Request):
        session_from(request)
        body = await json_body(request, 131_072)
        return workspace.collective_create(body)

    @app.get("/api/collective/{inquiry_id}")
    async def collective_detail(request: Request, inquiry_id: str):
        session_from(request)
        return await run_in_threadpool(workspace.collective_detail, inquiry_id)

    @app.patch("/api/collective/{inquiry_id}")
    async def collective_update(request: Request, inquiry_id: str):
        session_from(request)
        body = await json_body(request, 65_536)
        expected = body.pop("version", None)
        return workspace.collective_update(inquiry_id, body, expected)

    @app.delete("/api/collective/{inquiry_id}")
    async def collective_delete(request: Request, inquiry_id: str):
        session_from(request)
        return workspace.collective_delete(inquiry_id)

    @app.post("/api/collective/{inquiry_id}/preflight")
    async def collective_preflight(request: Request, inquiry_id: str):
        session_from(request)
        return await run_in_threadpool(workspace.collective_preflight, inquiry_id)

    @app.post("/api/collective/{inquiry_id}/approve")
    async def collective_approve(request: Request, inquiry_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        return workspace.collective_approve(inquiry_id, body)

    @app.post("/api/collective/{inquiry_id}/start")
    async def collective_start(request: Request, inquiry_id: str):
        session_from(request)
        key = request.headers.get("idempotency-key")
        if key is not None and (not key or len(key) > 128):
            raise GuiError("INVALID_IDEMPOTENCY_KEY", "The idempotency key is invalid.")
        return workspace.collective_start(inquiry_id, key)

    @app.get("/api/collective/{inquiry_id}/run")
    async def collective_run(request: Request, inquiry_id: str):
        session_from(request)
        return workspace.collective_run(inquiry_id)

    @app.post("/api/collective/{inquiry_id}/pause")
    async def collective_pause(request: Request, inquiry_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        return workspace.collective_pause(inquiry_id, str(body.get("reason") or "Pause requested")[:500])

    @app.post("/api/collective/{inquiry_id}/resume")
    async def collective_resume(request: Request, inquiry_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        return workspace.collective_resume(inquiry_id, str(body.get("reason") or "Resume requested")[:500])

    @app.post("/api/collective/{inquiry_id}/stop")
    async def collective_stop(request: Request, inquiry_id: str):
        session_from(request)
        body = await json_body(request, 16_384)
        return workspace.collective_stop(inquiry_id, str(body.get("reason") or "Stop requested")[:500])

    @app.post("/api/collective/{inquiry_id}/replacement")
    async def replacement(request: Request, inquiry_id: str):
        session_from(request)
        body = await json_body(request, 4096)
        if body.get("new_draft") is not True:
            raise GuiError("CONFIRMATION_REQUIRED", "Confirm a new draft and separate allowance.")
        try:
            return await run_in_threadpool(workspace.collective.replacement, inquiry_id, body.get("attempt"))
        except (ValueError, RuntimeError) as exc:
            raise GuiError("REPLACEMENT_BLOCKED", "Review the unresolved attempt before branching.", status=409) from exc

    @app.post("/api/collective/{inquiry_id}/reconcile")
    async def collective_reconcile(request: Request, inquiry_id: str):
        session_from(request)
        return await run_in_threadpool(workspace.collective_reconcile, inquiry_id)

    @app.get("/api/collective/{inquiry_id}/export")
    async def collective_export(request: Request, inquiry_id: str):
        session_from(request)
        data, name, manifest = await run_in_threadpool(workspace.collective_export_bytes, inquiry_id)
        return Response(content=data, media_type="application/zip", headers={
            **headers(), "Content-Disposition": f'attachment; filename="{name}"',
            "X-Commons-Manifest": json.dumps(manifest, sort_keys=True),
        })

    @app.get("/api/diagnostics")
    async def diagnostics(request: Request):
        session_from(request)
        return await run_in_threadpool(workspace.diagnostics)

    # --------------------------------------------------------------- archives
    @app.post("/api/archives")
    async def upload_archive(request: Request):
        session_from(request)
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > 128 * 1024 * 1024:
            raise GuiError("ARCHIVE_TOO_LARGE", "The archive exceeds the 128 MiB upload limit.", 413)
        staged = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
        total = 0
        try:
            async for chunk in request.stream():
                total += len(chunk)
                if total > 128 * 1024 * 1024:
                    raise GuiError("ARCHIVE_TOO_LARGE", "The archive exceeds the 128 MiB upload limit.", 413)
                staged.write(chunk)
            staged.seek(0)
            return await run_in_threadpool(workspace.stage_archive, staged)
        finally:
            staged.close()

    @app.get("/api/archives/{token}")
    async def archive_preview(request: Request, token: str):
        session_from(request)
        return workspace.preview_archive(token)

    @app.post("/api/archives/{token}/commit")
    async def archive_commit(request: Request, token: str):
        session_from(request)
        return await run_in_threadpool(workspace.commit_archive, token)

    # -------------------------------------------------------------------- SSE
    @app.get("/api/projects/{project_id}/stream")
    async def stream(request: Request, project_id: str):
        session = session_from(request)
        last = request.headers.get("last-event-id")
        query = request.query_params.get("after")

        def parse(value):
            try:
                return int(value) if value not in (None, "") else None
            except (TypeError, ValueError):
                return None

        query_after = parse(query)
        last_after = parse(last)
        # A reconnect resumes after Last-Event-ID. A first connection without a
        # cursor starts at the snapshot cursor so history is not replayed.
        if last_after is not None and (query_after is None or query_after <= 0):
            after = last_after
        elif query_after is not None and query_after > 0:
            after = query_after
        else:
            after = None

        async def generate():
            cursor = max(0, after or 0)
            last_run = "init"
            last_beat = time.monotonic()
            yield "retry: 1500\n\n"
            try:
                snapshot = workspace.snapshot(project_id)
                if after is None:
                    cursor = max(cursor, int(snapshot["cursor"]))
                yield _sse("snapshot", {"project": snapshot["project"], "cursor": snapshot["cursor"],
                                        "run": snapshot["run"]})
            except GuiError as exc:
                yield _sse("error", exc.payload())
                return
            while True:
                if sessions.get(session.id) is None:
                    yield _sse("error", {"error": {"code": "AUTH_REQUIRED",
                                                   "message": "The local session ended. Reopen The Commons."}})
                    return
                if await request.is_disconnected():
                    return
                try:
                    batch = workspace.project_events(project_id, cursor, 200)
                    for event in batch["events"]:
                        cursor = max(cursor, event["seq"])
                        yield f"id: {event['seq']}\n" + _sse("ledger", event)
                    run = workspace.current_run(project_id)
                    encoded = json.dumps(run, sort_keys=True) if run else "null"
                    if encoded != last_run:
                        last_run = encoded
                        yield _sse("run", {"run": run})
                    if time.monotonic() - last_beat > 15:
                        last_beat = time.monotonic()
                        yield ": heartbeat\n\n"
                except GuiError as exc:
                    yield _sse("error", exc.payload())
                    return
                except Exception:
                    yield _sse("error", {"error": {"code": "STREAM_ERROR",
                                                   "message": "The local stream will retry."}})
                    return
                await asyncio.sleep(1.0)

        return StreamingResponse(generate(), media_type="text/event-stream",
                                 headers={**headers(), "Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no",
                                          "Connection": "keep-alive"})

    # ----------------------------------------------------------------- static
    assets = static / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    @app.get("/{path:path}")
    async def spa(request: Request, path: str):
        if path.startswith("api/"):
            raise GuiError("NOT_FOUND", "The requested API route does not exist.", status=404)
        candidate = (static / path).resolve()
        if static.resolve() in candidate.parents and candidate.is_file():
            return FileResponse(candidate)
        if path.startswith("assets/") or Path(path).suffix.lower() in {
                ".js", ".css", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico",
                ".woff", ".woff2", ".ttf", ".json"}:
            raise GuiError("NOT_FOUND", "The requested static asset does not exist.", status=404)
        index = static / "index.html"
        if index.is_file():
            return FileResponse(index, headers=headers())
        return error("UI_NOT_BUILT", "The interface assets are not built. Run the web build.", 503)

    return app


def _sse(event, data):
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=True, separators=(',', ':'))}\n\n"
