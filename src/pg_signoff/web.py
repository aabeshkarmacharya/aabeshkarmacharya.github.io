"""The reviewers' pages, a small JSON API, and the MCP endpoint, in one app."""

import contextlib
import logging
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import anyio.to_thread
from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from pg_signoff.core import Signoff, WrongState
from pg_signoff.display import by_table, plain_sight
from pg_signoff.tools import build

log = logging.getLogger("pg_signoff")
COOKIE = "signoff"
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",  # not no-referrer: browsers would then send "Origin: null" with our own forms
    "Cache-Control": "no-store",
}


def when(at: datetime) -> str:
    """A time with its zone, as reviewers may not be where the server is."""
    return f"{at:%H:%M %Z} on {at.day} {at:%B %Y}"


class AgentsOnly:
    """Lets a request through to the MCP endpoint if it carries an agent's token, and remembers whose it is."""

    def __init__(self, app: ASGIApp, signoff: Signoff, who: ContextVar[str]) -> None:
        self.app, self.signoff, self.who = app, signoff, who

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        scheme, _, token = Request(scope).headers.get("authorization", "").partition(" ")
        name = await anyio.to_thread.run_sync(self.signoff.who, "agent", token) if scheme.lower() == "bearer" and token else None
        if name is None:
            return await Response("An agent's token is needed\n", 401, {"WWW-Authenticate": "Bearer"})(scope, receive, send)
        mark = self.who.set(name)
        try:
            await self.app(scope, receive, send)
        finally:
            self.who.reset(mark)


class Decision(BaseModel):
    """A reviewer's decision, over the API."""

    decision: Literal["approve", "reject"]
    print: str = Field(description="The change's print, as you read it. The decision counts only for those rows")
    comment: str = Field(default="", max_length=2000)


def create_app(signoff: Signoff, public_url: str = "http://localhost:8000") -> FastAPI:
    agent: ContextVar[str] = ContextVar("agent")
    host = urlsplit(public_url).netloc
    mcp = build(signoff, agent.get, public_url)
    endpoint = mcp.streamable_http_app(
        transport_security=TransportSecuritySettings(
            allowed_hosts=[host, "localhost:*", "127.0.0.1:*"],
            allowed_origins=[public_url, "http://localhost:*", "http://127.0.0.1:*"],
        )
    )
    pages = Jinja2Templates(Path(__file__).parent / "templates")
    pages.env.filters.update(plain=plain_sight, when=when)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await anyio.to_thread.run_sync(signoff.open)
        stop = threading.Event()

        def finish_what_was_approved() -> None:
            while not stop.is_set():
                try:
                    signoff.resume()
                except Exception:
                    log.exception("could not look for approved changes")
                stop.wait(5)

        worker = threading.Thread(target=finish_what_was_approved, daemon=True)
        worker.start()
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            stop.set()
            await anyio.to_thread.run_sync(worker.join, 10)
            await anyio.to_thread.run_sync(signoff.close)

    app = FastAPI(title="pg-signoff", lifespan=lifespan, docs_url="/api", redoc_url=None, openapi_url="/api/openapi.json")

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        origin = request.headers.get("origin")
        if (
            request.method == "POST"
            and not request.url.path.startswith("/mcp")
            and origin
            and urlsplit(origin).netloc != request.headers.get("host")
        ):
            return Response("That form was on another site\n", 403)
        response = await call_next(request)
        if request.url.path != "/api":  # the API's documentation loads its script from a CDN
            for name, value in HEADERS.items():
                response.headers.setdefault(name, value)
        return response

    # The pages -----------------------------------------------------------------------

    def signed_in(request: Request) -> str | None:
        return signoff.who("reviewer", request.cookies.get(COOKIE, ""))

    def page(request: Request, name: str, status: int = 200, **what: Any) -> HTMLResponse:
        return pages.TemplateResponse(request, name, what, status)

    def show(request: Request, reviewer: str, change: int, status: int = 200, problem: str | None = None) -> HTMLResponse:
        try:
            c = signoff.get(change)
        except WrongState as error:
            return page(request, "message.html", 404, reviewer=reviewer, title=str(error))
        decisions, shown = signoff.decisions(change), signoff.shown(change)
        tables = by_table(c["rows"], shown["rows"])
        return page(
            request,
            "change.html",
            status,
            reviewer=reviewer,
            c=c,
            tables=tables,
            open=any(cell.kind == "open" for t in tables for r in t["rows"] for cell in r["cells"].values()),
            now_does=by_table(c["now_does"] or [], shown["now_does"] or []),
            decisions=decisions,
            decided=any(d["reviewer"] == reviewer for d in decisions),
            problem=problem,
        )

    @app.get("/login", include_in_schema=False)
    def login_form(request: Request) -> Response:
        return page(request, "login.html")

    @app.post("/login", include_in_schema=False)
    def login(request: Request, token: Annotated[str, Form()]) -> Response:
        if not signoff.who("reviewer", token.strip()):
            return page(request, "login.html", 403, problem="That isn't a reviewer's token.")
        response = RedirectResponse("/", 303)
        response.set_cookie(
            COOKIE, token.strip(), httponly=True, samesite="strict", secure=public_url.startswith("https"), max_age=12 * 3600
        )
        return response

    @app.post("/logout", include_in_schema=False)
    def logout() -> Response:
        response = RedirectResponse("/login", 303)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/", include_in_schema=False)
    def home(request: Request, reviewer: Annotated[str | None, Depends(signed_in)]) -> Response:
        if not reviewer:
            return RedirectResponse("/login", 303)
        return page(request, "list.html", reviewer=reviewer, waiting=signoff.changes(True), settled=signoff.changes(False))

    @app.get("/changes/{change}", include_in_schema=False)
    def read(request: Request, change: int, reviewer: Annotated[str | None, Depends(signed_in)]) -> Response:
        return show(request, reviewer, change) if reviewer else RedirectResponse("/login", 303)

    @app.post("/changes/{change}", include_in_schema=False)
    def decide(
        request: Request,
        change: int,
        reviewer: Annotated[str | None, Depends(signed_in)],
        decision: Annotated[Literal["approve", "reject"], Form()],
        print: Annotated[str, Form()],
        comment: Annotated[str, Form(max_length=2000)] = "",
    ) -> Response:
        if not reviewer:
            return RedirectResponse("/login", 303)
        try:
            signoff.decide(change, reviewer, decision == "approve", print, comment.strip())
        except WrongState as error:
            return show(request, reviewer, change, 409, str(error))
        return RedirectResponse(f"/changes/{change}", 303)

    @app.get("/style.css", include_in_schema=False)
    def style() -> Response:
        return Response(
            (Path(__file__).parent / "templates" / "style.css").read_text("utf-8"),
            media_type="text/css",
            headers={"Cache-Control": "max-age=3600"},
        )

    # The API -------------------------------------------------------------------------

    def token_of(request: Request) -> str:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        name = signoff.who("reviewer", token) if scheme.lower() == "bearer" else None
        if not name:
            raise HTTPException(401, "A reviewer's token is needed", {"WWW-Authenticate": "Bearer"})
        return name

    Reviewer = Annotated[str, Depends(token_of)]

    @app.get("/api/changes", tags=["changes"])
    def list_changes(_: Reviewer, waiting: bool = True) -> list[dict[str, Any]]:
        """The changes that are waiting for somebody, or the 50 settled last."""
        return signoff.changes(waiting)

    @app.get("/api/changes/{change}", tags=["changes"])
    def get_change(_: Reviewer, change: int) -> dict[str, Any]:
        """One change, its rows before and after, and who has decided what."""
        try:
            return {**signoff.get(change), **signoff.shown(change), "decisions": signoff.decisions(change)}
        except WrongState as error:
            raise HTTPException(404, str(error)) from error

    @app.post("/api/changes/{change}/decision", tags=["changes"])
    def decide_change(reviewer: Reviewer, change: int, body: Decision) -> dict[str, Any]:
        """Approve or reject a change. The last approval it needs applies it before this answers."""
        try:
            return signoff.decide(change, reviewer, body.decision == "approve", body.print, body.comment)
        except WrongState as error:
            raise HTTPException(409, str(error)) from error

    @app.get("/healthz", tags=["service"])
    def healthz() -> dict[str, int]:
        """Answers once the database does."""
        return signoff.ask("select count(*)::int as waiting from signoff.change where status = 'waiting' and expires_at > now()")[
            0
        ]

    app.mount("/", AgentsOnly(endpoint, signoff, agent))
    return app
