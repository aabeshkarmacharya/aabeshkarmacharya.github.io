"""The MCP tools an agent gets.  There isn't one that approves anything."""

import time
from collections.abc import Callable
from typing import Annotated, Any

import anyio.to_thread
import psycopg
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from pg_signoff.core import Row, Signoff, SignoffError

INSTRUCTIONS = """\
This is a PostgreSQL database that you can read but not change directly.
1. Look at describe_tables and run_query first.
2. To change rows, call propose_change with the SQL and a reason. It is tried out and rolled back, and you get
   back the rows it would change, including any that triggers and cascades would change. Check that they are the
   ones you meant. If they aren't, call withdraw_change and propose a better one. The statements of one change are
   looked at together, so a second statement can put right what a trigger does.
3. A person then approves or rejects it. Call check_change to find out. Nothing is changed until it says applied.
4. If it was rejected, read the comment, and if there is a way to do what was asked that deals with it, propose that.
   If it went stale, the rows were changed by someone else in the meantime: look at them again before you propose
   anything new.
Never tell anyone that a change was made unless check_change says applied."""

NEXT = {
    "waiting": "A person has to approve this. Nothing has been changed yet.",
    "approved": "It was approved and is about to be applied. Check again in a moment.",
    "applied": "It was approved and committed.",
    "rejected": "A person rejected it. Nothing was changed. Read the comment before you try anything else.",
    "stale": "It was approved, but by then the rows were different, so nothing was changed. Read them again before you propose a new change.",
    "withdrawn": "You withdrew it. Nothing was changed.",
    "expired": "Nobody decided in time. Nothing was changed.",
    "failed": "It was approved, but PostgreSQL wouldn't apply it. Nothing was changed.",
}


class Change(BaseModel):
    """Where a change stands."""

    change: int = Field(description="Its number, for check_change and withdraw_change")
    status: str
    what_it_means: str
    rows: list[dict[str, Any]] = Field(
        description="The rows it changes. Each column has its value before and after. Until it is applied,"
        " a new id reads 'new 1' and the current time reads 'when applied'"
    )
    approvals_needed: int
    comment: str | None = Field(default=None, description="What the reviewer or the database said")
    does_now: list[dict[str, Any]] | None = Field(default=None, description="For a stale change, the rows it would change now")
    review_at: str


class Rows(BaseModel):
    """What a query returned."""

    columns: list[str]
    rows: list[list[Any]]
    more: bool = Field(description="True if there were more rows than the limit")


def said(error: SignoffError) -> str:
    """With one column hidden, PostgreSQL refuses select * as if the whole table were.  Agents have given up over that."""
    if not isinstance(error.__cause__, psycopg.errors.InsufficientPrivilege):
        return str(error)
    return f"{error}. describe_tables lists the columns you may use. Name them, because * asks for the others as well"


def build(signoff: Signoff, agent: Callable[[], str], review_url: str) -> MCPServer:
    """A server for the agent that agent() names."""
    mcp = MCPServer("pg-signoff", instructions=INSTRUCTIONS)
    looks = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    def told(c: Row) -> Change:
        seen = signoff.for_agent(c["id"])
        return Change(
            change=c["id"],
            status=c["status"],
            what_it_means=NEXT[c["status"]],
            rows=seen["rows"],
            approvals_needed=c["needs"],
            comment=c["note"],
            does_now=seen["now_does"],
            review_at=f"{review_url}/changes/{c['id']}",
        )

    @mcp.tool(title="Describe the tables", annotations=looks)
    def describe_tables(
        tables: Annotated[list[str], Field(description="Only these, such as orders or sales.orders. Leave it out for all")] = [],  # noqa: B006
    ) -> list[dict[str, Any]]:
        """List the tables you can read, with their columns, constraints, triggers, and what you may ask to change.

        If there are more than 30, you get their names and have to ask again for the ones you need."""
        try:
            found = signoff.tables(tables)
        except SignoffError as error:
            raise ToolError(str(error)) from error
        return found if tables or len(found) <= 30 else [{"table": t["table"]} for t in found]

    @mcp.tool(title="Read some rows", annotations=looks)
    def run_query(
        sql: Annotated[str, Field(description="One SELECT statement")],
        limit: Annotated[int, Field(ge=1, le=200, description="The most rows to return")] = 50,
    ) -> Rows:
        """Run one read-only query."""
        try:
            return Rows(**signoff.query(sql, limit))
        except SignoffError as error:
            raise ToolError(said(error)) from error

    @mcp.tool(
        title="Propose a change",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    )
    def propose_change(
        reason: Annotated[
            str, Field(min_length=5, max_length=2000, description="Why it is needed, for the person who will review it")
        ],
        statements: Annotated[
            list[str],
            Field(
                min_length=1,
                max_length=20,
                description="INSERT, UPDATE, DELETE or MERGE, one statement in each entry. They succeed or fail together."
                " Leave out ids that the database fills in. To add a row and others that belong to it, use one statement:"
                " WITH o AS (INSERT INTO orders (...) VALUES (...) RETURNING id) INSERT INTO order_lines SELECT id, ... FROM o",
            ),
        ],
    ) -> Change:
        """Ask for rows to be changed. It is tried out and rolled back, then a person decides. This changes nothing by itself."""
        try:
            return told(signoff.propose(agent(), reason, statements))
        except SignoffError as error:
            raise ToolError(f"Not proposed: {said(error)}") from error

    @mcp.tool(title="Check on a change", annotations=looks)
    async def check_change(
        change: int,
        wait_seconds: Annotated[int, Field(ge=0, le=50, description="Wait up to this long for a decision")] = 0,
    ) -> Change:
        """Find out whether a change you proposed was applied."""
        until = time.monotonic() + wait_seconds
        try:
            while True:
                row = await anyio.to_thread.run_sync(signoff.get, change, agent())
                if row["status"] not in ("waiting", "approved") or time.monotonic() >= until:
                    return await anyio.to_thread.run_sync(told, row)
                await anyio.sleep(0.5)
        except SignoffError as error:
            raise ToolError(str(error)) from error

    @mcp.tool(
        title="Withdraw a change",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    )
    def withdraw_change(change: int) -> Change:
        """Take back a change that nobody has decided on yet."""
        try:
            return told(signoff.withdraw(change, agent()))
        except SignoffError as error:
            raise ToolError(str(error)) from error

    return mcp
