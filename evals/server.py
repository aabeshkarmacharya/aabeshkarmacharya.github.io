"""Gives each run its own shop, one of two ways to reach it over MCP, and a grade at the end.

/<slot>/signoff/mcp is pg-signoff with a scripted reviewer, who approves a change if its rows are
exactly the ones the right SQL would change, and turns it down with a reason if not.
/<slot>/direct/mcp is what most PostgreSQL servers for agents offer: a tool that runs any SQL.
That shop has no trace of pg-signoff in it, and its login has the same rights.
"""

import contextlib
import json
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import psycopg
import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from psycopg.rows import dict_row
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent / "tests")]
from conftest import OWNER, ROOT, TABLES, Shop, make  # noqa: E402
from tasks import TASKS  # noqa: E402

from pg_signoff.core import TABLES as DESCRIBE  # noqa: E402
from pg_signoff.tools import build  # noqa: E402

SHOP, SCHEMA, GRANTS = ((ROOT / p).read_text("utf-8") for p in ("demo/shop.sql", "src/pg_signoff/schema.sql", "demo/grants.sql"))
# New rows get ids over 100, so that they can be told from the old ones.
NEW_IDS = "".join(f"alter table {t} alter id restart 101; " for t in ("customers", "products", "orders", "refunds"))
BY_NAME = {t.name: t for t in TASKS}
EVERYTHING = " union all ".join(f"select '{t}', to_jsonb(x)::text from {t} x" for t in TABLES)


def tidy(rows):
    """Rows without the values that are different every time: new ids, and the time."""
    out = []
    for table, text in rows.elements():
        row = json.loads(text, parse_float=str)
        loose = {"updated_at", "placed_at", "created_at"} | {k for k in ("id", "order_id") if row.get(k, 0) > 100}
        out.append((table, json.dumps({k: v for k, v in row.items() if k not in loose}, sort_keys=True)))
    return Counter(out)


class Slot:
    def __init__(self, n: int) -> None:
        self.n, self.shop, self.stop = n, None, threading.Event()
        self.direct = MCPServer("postgres")

        @self.direct.tool()
        def execute_sql(sql: str) -> str:
            """Run SQL on the PostgreSQL database and get the rows back. Changes are committed."""
            try:
                with psycopg.connect(self.dsn) as db:
                    found = db.execute(sql.encode())
                    return json.dumps(found.fetchmany(200), default=str) if found.description else f"{found.statusmessage}"
            except psycopg.Error as error:
                raise ToolError(str(error)) from error

        @self.direct.tool()
        def describe_tables() -> list[dict]:
            """List the tables you can read, with their columns, constraints, triggers, and what you may change."""
            with psycopg.connect(self.dsn, row_factory=dict_row) as db:
                found = db.execute(DESCRIBE, {"names": []}).fetchall()
            return [{k: v for k, v in table.items() if k != "asked_for"} for table in found]

    def server(self, how: str) -> MCPServer:
        return self.direct if how == "direct" else build(self.shop.s, lambda: "agent", "http://review.example")

    def close(self) -> None:
        self.stop.set()
        if self.shop:
            self.shop.close()
            self.shop = None

    def reset(self, how: str, task: str) -> None:
        self.close()
        self.task, self.calls, name = BY_NAME[task], [], f"eval_{self.n}"
        login = "signoff_agent" if how == "signoff" else "shop_agent"
        with psycopg.connect(OWNER, autocommit=True) as db, contextlib.suppress(psycopg.Error):
            db.execute("create role shop_agent login password 'a'")
        grants = GRANTS if how == "signoff" else GRANTS.split("\n", 2)[2].replace("signoff_agent", login)
        make(name, SHOP, SCHEMA if how == "signoff" else "select 1", grants, self.task.setup or "select 1", NEW_IDS)
        self.owner, self.dsn = f"{OWNER} dbname={name}", f"{OWNER.split()[0]} dbname={name} user={login} password=a"
        self.wrong_proposals, self.sold, self.nothing = 0, not self.task.meanwhile, self.after("")
        self.right = [self.after(sql) for sql in self.task.right]
        if how == "signoff":
            self.shop, self.stop = Shop(name), threading.Event()
            threading.Thread(target=self.review, args=(self.stop, self.shop), daemon=True).start()

    def now(self) -> Counter:
        with psycopg.connect(self.owner) as db:
            return Counter(db.execute(EVERYTHING).fetchall())

    def after(self, sql: str) -> Counter:
        """What the shop looks like when its own sale and this SQL have gone through."""
        with psycopg.connect(self.owner) as db:
            db.execute(self.task.meanwhile or "select 1")
            db.execute(sql or "select 1")
            db.execute("set constraints all immediate")
            there = Counter(db.execute(EVERYTHING).fetchall())
            db.rollback()
        return tidy(there)

    def sell(self) -> None:
        if not self.sold:
            with psycopg.connect(self.owner) as db:
                db.execute(self.task.meanwhile)
            self.sold = True

    def review(self, stop: threading.Event, shop: Shop) -> None:
        while not stop.wait(0.3):
            with contextlib.suppress(Exception):
                for change in shop.s.changes(waiting=True):
                    if change["status"] != "waiting" or time.time() - change["created_at"].timestamp() < 1:
                        continue
                    if not self.sold:
                        self.sell()
                        shop.approve(change)  # right when it was proposed, and out of date by now
                        continue
                    there = self.now()
                    for r in change["rows"]:
                        table = r["table"].removeprefix("public.")
                        if r["before"]:
                            there[
                                next(k for k in there if k[0] == table and json.loads(k[1], parse_float=str) == r["before"])
                            ] -= 1
                        if r["after"]:
                            there[table, json.dumps(r["after"])] += 1
                    good = tidy(+there) in self.right
                    self.wrong_proposals += not good
                    shop.s.decide(change["id"], "reviewer", good, change["print"], "" if good else self.task.if_wrong)

    def grade(self) -> dict:
        time.sleep(1.5)
        self.sell()  # so that both ways are graded against the same day at the shop
        end = tidy(self.now())
        proposals = self.shop.do("select status, statements, note from signoff.change order by id") if self.shop else []
        return {
            "right": end in self.right,
            "changed": end != self.nothing,
            "wrong_proposals": self.wrong_proposals,
            "proposals": proposals,
            "calls": self.calls,
            # MCP says no more than this when a tool itself breaks, and then the run is worth nothing.
            "broken": any(c["got"].strip() == f"Error executing tool {c['tool']}" for c in self.calls),
        }

    def note(self, asked: bytes, answered: bytes) -> None:
        """Keep what the agent called and what it got, for reading afterwards."""
        with contextlib.suppress(ValueError):
            call = json.loads(asked)
            if call.get("method") == "tools/call":
                got = json.loads(answered).get("result", {})
                text = " ".join(c.get("text", "") for c in got.get("content", []))
                with_ = call["params"].get("arguments", {})
                self.calls.append(
                    {"tool": call["params"]["name"], "with": with_, "failed": bool(got.get("isError")), "got": text[:400]}
                )


slots = [Slot(n) for n in range(int(sys.argv[1]) if len(sys.argv) > 1 else 4)]


def route(slot: Slot) -> list[Mount]:
    class Lazy:
        """pg-signoff's server needs the shop, and that is new for each run."""

        def __init__(self, how: str) -> None:
            self.how = how

        async def __call__(self, scope, receive, send):
            server = slot.server(self.how)
            app = server.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True)
            asked, answered = bytearray(), bytearray()

            async def hear():
                message = await receive()
                asked.extend(message.get("body", b""))
                return message

            async def say(message):
                answered.extend(message.get("body", b""))
                await send(message)

            async with server.session_manager.run():
                await app({**scope, "path": "/mcp", "raw_path": b"/mcp", "root_path": ""}, hear, say)
            slot.note(bytes(asked), bytes(answered))

    return [Mount(f"/{slot.n}/{how}", Lazy(how)) for how in ("direct", "signoff")]


def reset(request):
    slots[int(request.path_params["n"])].reset(request.path_params["how"], request.path_params["task"].replace("_", " "))
    return JSONResponse({"ok": True})


def grade(request):
    return JSONResponse(slots[int(request.path_params["n"])].grade())


app = Starlette(
    routes=[Route("/reset/{n}/{how}/{task}", reset), Route("/grade/{n}", grade), *[m for s in slots for m in route(s)]]
)
if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8770, log_level="warning")
