"""Runs an agent's SQL and keeps the changes.

What may be committed is decided in schema.sql.  This module opens the sessions,
calls the functions there in the right order, and turns PostgreSQL's errors into
something an agent or a reviewer can act on.
"""

import json
import re
import secrets
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any

import psycopg
from opentelemetry import metrics, trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from psycopg.rows import dict_row
from psycopg.types.json import set_json_loads
from psycopg.types.string import TextLoader
from psycopg_pool import ConnectionPool

Row = dict[str, Any]

tracer = trace.get_tracer("pg_signoff")
_meter = metrics.get_meter("pg_signoff")
_changes = _meter.create_counter("signoff.changes", description="Changes, by what became of them")
_run_time = _meter.create_histogram("signoff.run.duration", "ms", "How long one run of a change's SQL kept its locks")
_wait_time = _meter.create_histogram("signoff.wait.duration", "s", "How long a change waited for a person")

WRITES = {"insert", "update", "delete", "merge", "with"}
READS = {"select", "with", "table", "values", "explain"}
AS_JSON = {"bool", "int2", "int4", "int8", "json", "jsonb"}
MOST_STATEMENTS = 20
TRIES = 3  # at two rehearsals that agree, since somebody else may have changed a row between them
LONGEST_CELL = 2000
NO_SECONDS = re.compile(  # a date, a time with a fraction of a second, or a uuid
    r"\d{4,}-\d\d-\d\d(T\d\d:\d\d:\d\d\.\d+(\+00:00)?)?(?![T ]\d)|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
)


class Exact(str):
    """A decimal as PostgreSQL wrote it.  A number all the same, and not a text."""

    __slots__ = ()


class SignoffError(Exception):
    """Something the caller can read and act on."""


class Refused(SignoffError):
    """The change can't be put in front of a reviewer as it is."""


class WrongState(SignoffError):
    """The change isn't where the caller thought it was."""


@dataclass(frozen=True)
class Limits:
    """How long the agent's SQL may take and wait.  PostgreSQL enforces them."""

    statement_ms: int = 5000
    lock_ms: int = 1000
    idle_ms: int = 10000


def first_word(sql: str) -> str:
    """The first word of a statement, past any comments.  They nest in PostgreSQL."""
    i = 0
    while i < len(sql):
        if sql[i].isspace():
            i += 1
        elif sql.startswith("--", i):
            i = sql.find("\n", i) + 1 or len(sql)
        elif sql.startswith("/*", i):
            depth, i = 1, i + 2
            while depth and i < len(sql):
                step = 1 if sql.startswith("/*", i) else -1 if sql.startswith("*/", i) else 0
                depth, i = depth + step, i + (2 if step else 1)
        else:
            break
    word = re.match(r"[a-z]+", sql[i:], re.I)
    return word[0].lower() if word else ""


class Signoff:
    """The service's two logins: one keeps the changes, the other runs what agents wrote."""

    def __init__(self, server_dsn: str, agent_dsn: str, limits: Limits | None = None, pool_size: int = 8) -> None:
        self.agent_dsn = agent_dsn
        self.limits = limits or Limits()
        self.pool = ConnectionPool(
            server_dsn,
            min_size=1,
            max_size=pool_size,
            kwargs={"row_factory": dict_row},
            configure=_exact,
            check=ConnectionPool.check_connection,  # PostgreSQL may have been restarted since it was last used
            open=False,
        )

    def open(self) -> None:
        self.pool.open(wait=True, timeout=30)

    def close(self) -> None:
        self.pool.close()

    # The two kinds of session ---------------------------------------------------------

    def ask(self, sql: str, params: Sequence[Any] = ()) -> list[Row]:
        """Run one statement as the service and commit it."""
        with self.pool.connection() as db:
            found = db.execute(sql, params)
            return found.fetchall() if found.description else []

    @contextmanager
    def agent_session(self) -> Iterator[psycopg.Connection[Any]]:
        """A new login each time, so nothing one change leaves in a session can reach the next."""
        limits = self.limits
        options = (
            f"-c statement_timeout={limits.statement_ms} -c lock_timeout={limits.lock_ms}"
            f" -c idle_in_transaction_session_timeout={limits.idle_ms} -c jit=off"  # compiling a query can take seconds of its own
        )
        session = psycopg.connect(self.agent_dsn, options=options, client_encoding="utf8", application_name="pg-signoff agent")
        try:
            yield session
        finally:
            session.close()  # which rolls back whatever wasn't committed

    def _why(self, error: psycopg.Error) -> str:
        return why(error) + (
            f". The most one statement may take is {self.limits.statement_ms / 1000:g} seconds"
            if isinstance(error, psycopg.errors.QueryCanceled)
            else ""
        )

    # Running a change -----------------------------------------------------------------

    def _run(self, statements: Sequence[str], change: int | None = None) -> tuple[str, str]:
        """Run the SQL once.  Commits only when the database says it did what was approved.

        Returns the database's verdict, and everything it said as JSON text.  The text goes back to the
        database as it is: read into Python and written again, 24.50 would be 24.5 and no longer match.
        """
        token = secrets.token_urlsafe(32)
        run = self.ask(
            "with old as (delete from signoff.run where state = 'new' and at < now() - interval '1 hour')"
            " insert into signoff.run (change, token_hash) values (%s, sha256(convert_to(%s, 'UTF8'))) returning id",
            [change, token],
        )[0]["id"]
        with tracer.start_as_current_span(
            "signoff.run", attributes={"signoff.run.kind": "apply" if change else "rehearse"}
        ) as span:
            began = time.perf_counter()
            with self.agent_session() as session:
                session.execute("select signoff.start(%s, %s)", [run, token])
                for sql in statements:
                    session.execute(sql.encode(), prepare=True)  # prepared, so it can only be one statement
                    session.execute("reset all")  # or it could lift the time limits for the next one
                session.execute("select signoff.closing(%s, %s)", [run, token])
                session.execute("set constraints all immediate")
                verdict, did, n = session.execute(
                    "select f ->> 'verdict', f::text, jsonb_array_length(f -> 'rows') from signoff.finish(%s, %s) f",
                    [run, token],
                ).fetchall()[0]
                if verdict == "applied":
                    session.commit()
                else:
                    session.rollback()
            took = (time.perf_counter() - began) * 1000
            span.set_attributes({"signoff.verdict": verdict, "signoff.rows": n})
            _run_time.record(took, {"kind": "apply" if change else "rehearse"})
            return verdict, did

    def propose(self, agent: str, reason: str, statements: Sequence[str]) -> Row:
        """Rehearse a change twice and, if both agree, put it in front of the reviewers."""
        statements = [s.strip().rstrip(";").rstrip() for s in statements if s.strip()]
        if not statements:
            raise Refused("there is no SQL in it")
        if len(statements) > MOST_STATEMENTS:
            raise Refused(f"it has {len(statements)} statements, and the most is {MOST_STATEMENTS}")
        for sql in statements:
            if first_word(sql) not in WRITES:
                raise Refused(
                    f"only INSERT, UPDATE, DELETE and MERGE can be proposed, and this starts with {first_word(sql).upper() or 'nothing'}"
                )
        with tracer.start_as_current_span("signoff.propose", attributes={"signoff.agent": agent}) as span:
            for left in reversed(range(TRIES)):
                try:
                    _, first = self._run(statements)
                    if _may_hold_the_time(first):  # which would look the same twice in the same second
                        time.sleep(1)
                    _, second = self._run(statements)
                    change = self.ask(
                        "select * from signoff.propose(%s, %s, %s, %s::jsonb, %s::jsonb, %s)",
                        [agent, reason, list(statements), first, second, _here()],
                    )[0]
                    break
                except psycopg.Error as error:
                    if left and (error.sqlstate == "SO005" or _passing(error)):
                        time.sleep(0.05)
                        continue
                    _changes.add(1, {"became": "refused"})
                    raise Refused(self._why(error)) from error
            span.set_attribute("signoff.change", change["id"])
            _changes.add(1, {"became": "waiting"})
            return change

    def decide(self, change: int, reviewer: str, approve: bool, seen: str, comment: str = "") -> Row:
        """Record what a person decided.  With enough approvals, apply the change."""
        with tracer.start_as_current_span("signoff.decide", attributes={"signoff.change": change, "signoff.approve": approve}):
            try:
                decided = self.ask(
                    "select * from signoff.decide(%s, %s, %s, %s, %s)", [change, reviewer, approve, seen, comment]
                )[0]
            except psycopg.Error as error:
                raise WrongState(why(error)) from error
            if decided["status"] in ("rejected", "expired"):
                _changes.add(1, {"became": decided["status"]})
            return self.apply(change) if decided["status"] == "approved" else decided

    def apply(self, change: int) -> Row:
        """Run an approved change for real.  Safe to call again: it can only be committed once."""
        row = self.get(change)
        if row["status"] != "approved":
            return row
        proposed = trace.get_current_span(TraceContextTextMapPropagator().extract({"traceparent": row["traceparent"] or ""}))
        links = [trace.Link(proposed.get_span_context())] if proposed.get_span_context().is_valid else []
        with tracer.start_as_current_span("signoff.apply", links=links, attributes={"signoff.change": change}) as span:
            try:
                verdict, did = self._run(row["statements"], change)
            except psycopg.Error as error:
                if _passing(error):
                    span.add_event("will be tried again", {"why": why(error)})
                elif error.sqlstate != "SO004":  # which says that somebody else has settled it
                    self._settle(change, "failed", self._why(error))
            else:
                if verdict == "stale":
                    self._settle(change, "stale", "it no longer does what was approved", did)
            after = self.get(change)
            span.set_attribute("signoff.status", after["status"])
            if after["status"] == "applied":
                _wait_time.record((after["settled_at"] - after["created_at"]).total_seconds())
            if after["status"] != "approved":
                _changes.add(1, {"became": after["status"]})
            return after

    def _settle(self, change: int, status: str, note: str, did: str | None = None) -> None:
        self.ask(
            "update signoff.change set status = %s, note = %s || coalesce('. Different by now: ' || (did ->> 'unlike'), ''), settled_at = now(),"
            " now_does = did -> 'rows' from (select %s::jsonb as did) d where id = %s and status = 'approved'",
            [status, note, did, change],
        )

    def resume(self) -> list[Row]:
        """Finish what was approved and never applied, say because the service was killed in between."""
        return [self.apply(c["id"]) for c in self.ask("select id from signoff.change where status = 'approved' order by id")]

    def withdraw(self, change: int, agent: str) -> Row:
        self.ask(
            "update signoff.change set status = 'withdrawn', settled_at = now() where id = %s and agent = %s and status = 'waiting'",
            [change, agent],
        )
        return self.get(change, agent)

    # Looking --------------------------------------------------------------------------

    def get(self, change: int, agent: str | None = None) -> Row:
        self.ask(
            "update signoff.change set status = 'expired', settled_at = now()"
            " where id = %s and status in ('waiting', 'approved') and expires_at < now()",
            [change],
        )
        found = self.ask(
            "select * from signoff.change where id = %s and (%s::text is null or agent = %s)", [change, agent, agent]
        )
        if not found:
            raise WrongState(f"there is no change {change}")
        return found[0]

    def changes(self, waiting: bool) -> list[Row]:
        return self.ask(
            "select * from signoff.change where (status in ('waiting', 'approved') and expires_at > now()) = %s order by id desc limit 50",
            [waiting],
        )

    def decisions(self, change: int) -> list[Row]:
        return self.ask("select * from signoff.decision where change = %s order by at", [change])

    def shown(self, change: int) -> Row:
        """The rows as a reviewer sees them, and for a stale change what it would have done instead."""
        return self.ask(f"select {SHOWN} from signoff.change c where id = %s", [change])[0]

    def for_agent(self, change: int) -> Row:
        """The same, as the agent may see it: columns it can't read are only named."""
        return self.ask(
            f"select signoff.for_agent(rows) as rows, signoff.for_agent(now_does) as now_does from (select {SHOWN} from signoff.change c where id = %s) s",
            [change],
        )[0]

    def query(self, sql: str, limit: int = 50) -> Row:
        """Read, as the agent, in a transaction that can't write and is never committed."""
        if first_word(sql) not in READS:
            raise Refused("this only reads.  To change something, propose it")
        rows: list[list[Any]] = []
        names: list[str] = []
        more = False
        try:
            with self.agent_session() as session, session.cursor() as cursor:
                session.read_only = True
                for kind in cursor.adapters.types:  # most of it as PostgreSQL writes it, which an agent can put back into its SQL
                    for oid in (kind.array_oid, *([] if kind.name in AS_JSON else [kind.oid])):
                        cursor.adapters.register_loader(oid, TextLoader)
                for row in cursor.stream(sql.strip().rstrip(";").encode()):  # row by row, as there may be millions
                    names = [c.name for c in cursor.description or ()]
                    if len(rows) == limit:
                        more = True
                        break
                    rows.append([_cut(cell) for cell in row])
        except psycopg.Error as error:
            raise Refused(self._why(error)) from error
        return {"columns": names, "rows": rows, "more": more}

    def tables(self, names: Sequence[str] = ()) -> list[Row]:
        """What the agent can see and change, as PostgreSQL's own grants say.  All of it, or the tables named."""
        try:
            with self.agent_session() as session:
                session.row_factory = dict_row
                found: list[Row] = session.execute(TABLES, {"names": list(names)}).fetchall()
        except psycopg.Error as error:
            raise Refused(self._why(error)) from error
        if missing := set(names) - {name for t in found for name in t.pop("asked_for")}:
            raise Refused(f"you can't read a table called {' or '.join(sorted(missing))}")
        rules = {r["tbl"]: r for r in self.ask("select signoff.name_of(tbl) as tbl, approvals, max_rows from signoff.rule")}
        for t in found:
            rule = rules.get(t["table"], {})
            t["approvals_needed"], t["most_rows"] = rule.get("approvals", 1), rule.get("max_rows", 100)
        return found

    # People ---------------------------------------------------------------------------

    def add_person(self, kind: str, name: str) -> str:
        """Let somebody in, and return the token they sign in with.  Only its hash is kept."""
        token = secrets.token_urlsafe(24)
        self.ask(
            "insert into signoff.person (name, kind, token_hash) values (%s, %s, sha256(convert_to(%s, 'UTF8')))"
            " on conflict (kind, name) do update set token_hash = excluded.token_hash, active = true",
            [name, kind, token],
        )
        return token

    def who(self, kind: str, token: str) -> str | None:
        found = self.ask(
            "select name from signoff.person where kind = %s and active and token_hash = sha256(convert_to(%s, 'UTF8'))",
            [kind, token],
        )
        return found[0]["name"] if found else None


SHOWN = "signoff.shown(c) as rows, signoff.canonical(c.now_does, c.late, c.settled_at) as now_does"
TABLES = """
select format('%%I.%%I', n.nspname, c.relname) as "table",
       (select json_agg(json_strip_nulls(json_build_object(
                            'name', a.attname, 'type', format_type(a.atttypid, a.atttypmod),
                            'required', a.attnotnull and not a.atthasdef and a.attidentity = '',
                            'filled_in_with', case when a.attidentity <> '' then 'the next id' else pg_get_expr(d.adbin, d.adrelid) end,
                            'may_change', has_column_privilege(c.oid, a.attnum, 'update'))) order by a.attnum)
          from pg_attribute a left join pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum
         where a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped and has_column_privilege(c.oid, a.attnum, 'select')) as columns,
       (select json_agg(pg_get_constraintdef(k.oid) order by k.contype desc, k.conname)
          from pg_constraint k where k.conrelid = c.oid and k.contype in ('p', 'u', 'f', 'c')) as constraints,
       (select json_agg(pg_get_triggerdef(t.oid) order by t.tgname)
          from pg_trigger t where t.tgrelid = c.oid and not t.tgisinternal and t.tgname !~ '^signoff_') as triggers,
       has_any_column_privilege(c.oid, 'insert') as may_add, has_table_privilege(c.oid, 'delete') as may_remove,
       array(select x from unnest(%(names)s::text[]) x where to_regclass(x) = c.oid) as asked_for
  from pg_class c join pg_namespace n on n.oid = c.relnamespace
 where c.relkind in ('r', 'p', 'v') and not c.relispartition
   and n.nspname not in ('pg_catalog', 'information_schema', 'signoff')
   and has_schema_privilege(n.oid, 'usage') and has_any_column_privilege(c.oid, 'select')
   and (%(names)s::text[] = '{}' or c.oid in (select to_regclass(x) from unnest(%(names)s::text[]) x))
 order by 1"""


def _exact(db: psycopg.Connection[Any]) -> None:
    """Read decimals as the text PostgreSQL wrote, so nobody is shown a rounded amount."""
    set_json_loads(partial(json.loads, parse_float=Exact), db)


def _may_hold_the_time(did: str) -> bool:
    """Did it write anything that could be a time in whole seconds: a number such as 1798761600, or a text with 09:30:00 in it?"""
    for row in json.loads(did, parse_float=Exact)["rows"]:
        for column, new in (row["after"] or {}).items():
            could_be = (
                abs(float(new)) >= 1e8
                if isinstance(new, int | Exact)
                else sum(c.isdigit() for c in NO_SECONDS.sub("", str(new))) >= 6
            )
            if could_be and new != (row["before"] or {}).get(column):
                return True
    return False


def _cut(cell: Any) -> Any:
    return f"{cell[:LONGEST_CELL]}... ({len(cell)} characters)" if isinstance(cell, str) and len(cell) > LONGEST_CELL else cell


def _passing(error: psycopg.Error) -> bool:
    """Worth another try: somebody else held a lock, or the connection went away.  Running out of time isn't."""
    return isinstance(error, psycopg.OperationalError) and not isinstance(error, psycopg.errors.QueryCanceled)


def _here() -> str | None:
    carrier: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    return carrier.get("traceparent")


def why(error: psycopg.Error) -> str:
    """PostgreSQL's own words, with its hint if it gave one."""
    said = error.diag.message_primary or str(error).strip()
    return said + (f" ({error.diag.message_hint})" if error.diag.message_hint else "")
