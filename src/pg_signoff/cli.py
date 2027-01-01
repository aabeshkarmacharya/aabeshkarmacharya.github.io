"""pg-signoff on the command line."""

import argparse
import os
import secrets
import signal
import sys
from importlib.resources import files
from typing import Any

import psycopg
from opentelemetry import metrics, trace
from psycopg import sql
from psycopg.conninfo import make_conninfo

from pg_signoff.core import Limits, Signoff, why
from pg_signoff.tools import build

# The agent's role, and every role it's a member of, because its SQL could switch to one of those.
ITS = """from pg_roles r where (r.rolname = 'signoff_agent' or pg_has_role('signoff_agent', r.oid, 'member')
                              and not (select rolsuper from pg_roles where rolname = 'signoff_agent'))"""
AS = "case when r.rolname = 'signoff_agent' then '' else ' as ' || r.rolname end"
OURS = "('pg_catalog'::regnamespace, 'information_schema'::regnamespace)"  # PostgreSQL's own schemas
CHECKS = [
    (
        "tables it can write to that nobody is watching",
        "watch them with pg-signoff install --watch, or revoke its right to write to them",
        # A view leads to the tables it reads from, and a table to those that inherit from it.
        f"""
        with recursive reach(start, rel) as (
            select c.oid, c.oid from pg_class c
             where c.relkind in ('r', 'p', 'f', 'v') and c.relnamespace not in {OURS}
               and (c.relkind <> 'v' or pg_relation_is_updatable(c.oid, true) & 28 <> 0)
               and exists (select {ITS} and has_schema_privilege(r.oid, c.relnamespace, 'usage'))
               and exists (select {ITS} and (has_any_column_privilege(r.oid, c.oid, 'insert, update') or has_table_privilege(r.oid, c.oid, 'delete')))
            union
            select start, next from reach, lateral (
                select inhrelid from pg_inherits where inhparent = rel
                union all
                select d.refobjid from pg_rewrite w join pg_depend d on d.classid = 'pg_rewrite'::regclass and d.objid = w.oid
                 where w.ev_class = rel and d.refclassid = 'pg_class'::regclass and d.refobjid <> rel) n(next)
        )
        select distinct signoff.name_of(rel) || case when rel = start then '' else ' through ' || signoff.name_of(start) end
          from reach join pg_class c on c.oid = rel
         where c.relkind in ('r', 'p', 'f')
           and not exists (select from pg_trigger t
                            where t.tgrelid = rel and t.tgfoid = 'signoff.capture()'::regprocedure and t.tgenabled in ('O', 'A'))""",
    ),
    (
        "functions it can call that run with somebody else's rights",
        "revoke execute on them from public and signoff_agent, or mark them stable if they only read",
        f"""
        select p.oid::regprocedure::text from pg_proc p
         where p.prosecdef and p.provolatile = 'v' and p.prorettype not in ('trigger'::regtype, 'event_trigger'::regtype)
           and p.pronamespace not in {OURS} and p.pronamespace <> 'signoff'::regnamespace
           and exists (select {ITS} and has_schema_privilege(r.oid, p.pronamespace, 'usage'))
           and exists (select {ITS} and has_function_privilege(r.oid, p.oid, 'execute'))""",
    ),
    (
        "functions it can call whose effects a rollback doesn't undo",
        "revoke execute on them from public and signoff_agent",
        f"""
        select distinct coalesce(e.extname::text, p.oid::regprocedure::text)
          from pg_proc p join pg_language l on l.oid = p.prolang
          left join (pg_depend d join pg_extension e on e.oid = d.refobjid) on d.classid = 'pg_proc'::regclass and d.objid = p.oid
                     and d.refclassid = 'pg_extension'::regclass and d.deptype = 'e'
         where (e.extname in ('dblink', 'http', 'pg_background', 'aws_lambda', 'aws_s3') or not l.lanpltrusted and l.lanname not in ('internal', 'c'))
           and p.prorettype not in ('trigger'::regtype, 'event_trigger'::regtype)
           and exists (select {ITS} and has_schema_privilege(r.oid, p.pronamespace, 'usage'))
           and exists (select {ITS} and has_function_privilege(r.oid, p.oid, 'execute'))""",
    ),
    (
        "what it may do besides changing rows",
        "revoke these from it, or from public if that is where it has them from",
        f"""
        select what || {AS} from (select r.*, unnest(array_remove(array[
                   case when rolsuper then 'superuser' end, case when rolcreaterole then 'create roles' end,
                   case when rolreplication then 'replicate' end, case when rolbypassrls then 'bypass row security' end], null)) as what {ITS}) r
        union all
        select 'act as ' || rolname {ITS} and (rolname = 'signoff_server' or rolname ~ '^pg_' and rolname not in
               ('pg_read_all_data', 'pg_read_all_settings', 'pg_read_all_stats', 'pg_stat_scan_tables', 'pg_monitor', 'pg_use_reserved_connections'))
        union all
        select distinct lower(a.privilege_type) || ' ' || signoff.name_of(c.oid) from pg_class c, aclexplode(c.relacl) a
         where (a.grantee = 0 or exists (select {ITS} and r.oid = a.grantee)) and c.relnamespace not in {OURS}
           and exists (select {ITS} and has_schema_privilege(r.oid, c.relnamespace, 'usage'))
           and (a.privilege_type in ('TRUNCATE', 'TRIGGER', 'REFERENCES', 'MAINTAIN') or c.relkind = 'S' and a.privilege_type = 'UPDATE')
        union all
        select 'create in ' || nspname from pg_namespace n
         where nspname !~ '^pg_' and exists (select {ITS} and has_schema_privilege(r.oid, n.oid, 'create'))
        union all
        select 'create schemas' where exists (select {ITS} and has_database_privilege(r.oid, current_database(), 'create'))""",
    ),
    (
        "things it owns, and so can alter",
        "give them to another owner",
        f"""
        select signoff.name_of(c.oid) || {AS} from pg_class c, (select r.oid, r.rolname {ITS}) r where c.relowner = r.oid and c.relkind in ('r', 'p', 'v', 'm', 'f', 'S')
        union all
        select p.oid::regprocedure::text || {AS} from pg_proc p, (select r.oid, r.rolname {ITS}) r where p.proowner = r.oid""",
    ),
    (
        "counting of changed rows",
        "turn it on, as it's how a write that wasn't recorded gets noticed",
        "select 'track_counts is off' where current_setting('track_counts') <> 'on'",
    ),
]
# These don't let a write through.  They are what people run into next.
NOTES = [
    (
        "No row-level security policy is for signoff_agent, so it sees no rows in",
        """
        select signoff.name_of(c.oid) from pg_class c
         where c.relrowsecurity and c.relnamespace <> 'signoff'::regnamespace and has_any_column_privilege('signoff_agent', c.oid, 'select')
           and not exists (select from pg_policy p, unnest(p.polroles) role
                            where p.polrelid = c.oid and (role = 0 or pg_has_role('signoff_agent', role, 'usage')))
           and not (select rolbypassrls or rolsuper from pg_roles where rolname = 'signoff_agent')""",
    ),
    (
        "It may add rows to a table and not use the sequence that numbers them (grant usage on the sequence)",
        """
        select signoff.name_of(s.oid) from pg_class s join pg_depend d on d.classid = 'pg_class'::regclass and d.objid = s.oid and d.deptype = 'a'
         where d.refclassid = 'pg_class'::regclass and has_any_column_privilege('signoff_agent', d.refobjid, 'insert')
           and case when s.relkind = 'S' then not has_sequence_privilege('signoff_agent', s.oid, 'usage') end""",
    ),
]


def dsn(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Set {name} to a PostgreSQL connection string")
    return value


def limits() -> Limits:
    given = os.environ.get("SIGNOFF_TIME_LIMIT", "5")
    try:
        return Limits(statement_ms=max(1, round(float(given) * 1000)))
    except ValueError:
        sys.exit(f"SIGNOFF_TIME_LIMIT is a number of seconds, and not {given!r}")


def service() -> Signoff:
    psycopg.connect(dsn("SIGNOFF_SERVER_DSN")).close()  # which says what is wrong at once, where a pool would keep trying
    signoff = Signoff(dsn("SIGNOFF_SERVER_DSN"), dsn("SIGNOFF_AGENT_DSN"), limits())
    signoff.open()
    return signoff


def install(args: argparse.Namespace) -> None:
    """Make the two roles and the signoff schema, and watch the tables named."""
    owner = dsn("SIGNOFF_OWNER_DSN")
    done = []
    with psycopg.connect(owner) as db:
        if db.info.server_version < 150000:
            sys.exit(f"This needs PostgreSQL 15 or newer, and the server has {db.info.server_version // 10000}")
        db.execute("set local lock_timeout = '3s'")
        for role, variable in (("signoff_server", "SIGNOFF_SERVER_DSN"), ("signoff_agent", "SIGNOFF_AGENT_DSN")):
            if db.execute("select 1 from pg_roles where rolname = %s", [role]).fetchone():
                continue
            password = secrets.token_urlsafe(24)
            db.execute(sql.SQL("create role {} login password {}").format(sql.Identifier(role), sql.Literal(password)))
            done.append(f"{variable}={make_conninfo(owner, user=role, password=password)!r}")
        if not db.execute("select to_regnamespace('signoff')").fetchone()[0]:  # type: ignore[index]
            if not done:
                done.append("The server has both roles already, so their passwords are the ones they were given then")
            db.execute(files("pg_signoff").joinpath("schema.sql").read_bytes())
            done.append("Installed the signoff schema")
        for table in args.watch:
            db.execute("select signoff.watch(%s::regclass)", [table])
            done.append(f"Watching {table}")
    print("\n".join(done))  # only now is it there to stay
    print("Now grant signoff_agent what it may read and ask to change, then run: pg-signoff doctor")


def listed(names: list[str], most: int = 10) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def problems(db: psycopg.Connection[Any]) -> list[str]:
    """Ways a write could get past the reviewers, each with what to do about it."""
    found = [(what, todo, [r[0] for r in db.execute(query.encode()).fetchall()]) for what, todo, query in CHECKS]
    return [f"{what}: {listed(sorted(names))}\n    ({todo})" for what, todo, names in found if names]


def notes(db: psycopg.Connection[Any]) -> list[str]:
    found = [(what, [r[0] for r in db.execute(query.encode()).fetchall()]) for what, query in NOTES]
    return [f"{what}: {listed(sorted(names))}" for what, names in found if names]


def look() -> tuple[list[str], list[str]]:
    """The problems, and what else is worth knowing."""
    with psycopg.connect(dsn("SIGNOFF_AGENT_DSN")) as db:
        who = db.execute("select session_user").fetchall()[0][0]
    if who != "signoff_agent":
        return [f"SIGNOFF_AGENT_DSN logs in as {who} and not as signoff_agent"], []
    with psycopg.connect(dsn("SIGNOFF_SERVER_DSN")) as db:
        return problems(db), notes(db)


def doctor(_: argparse.Namespace) -> None:
    """Look for ways a write could get past the reviewers."""
    found, worth_knowing = look()
    for note in worth_knowing:
        print(note)
    if found:
        sys.exit("\n  ".join(["The agent's login can do more than it should:", *found]))
    print("Nothing found. The agent's role can only change watched tables, and only through a reviewer.")


def rule(args: argparse.Namespace) -> None:
    """Ask for more approvals, or allow more or fewer rows, in one table."""
    given = {"approvals": args.approvals, "max_rows": args.max_rows, "may_differ": args.may_differ}
    given = {name: value for name, value in given.items() if value is not None}
    with psycopg.connect(dsn("SIGNOFF_OWNER_DSN")) as db:
        for column in args.may_differ or []:
            db.execute(
                "select has_column_privilege(%s::regclass, %s, 'select')", [args.table, column]
            )  # fails if there is no such column
        db.execute("insert into signoff.rule (tbl) values (%s::regclass) on conflict do nothing", [args.table])
        for name, value in given.items():
            db.execute(
                sql.SQL("update signoff.rule set {} = %s where tbl = %s::regclass").format(sql.Identifier(name)),
                [value, args.table],
            )
        now = db.execute(
            "select approvals, max_rows, may_differ from signoff.rule where tbl = %s::regclass", [args.table]
        ).fetchall()[0]
    print(
        f"{args.table}: {now[0]} approval(s), at most {now[1]} rows at once"
        + (f", {', '.join(now[2])} may differ" if now[2] else "")
    )


def person(args: argparse.Namespace) -> None:
    """Add a reviewer, or an agent that connects over HTTP, and print the token."""
    signoff = service()
    print(signoff.add_person(args.kind, args.name))
    signoff.close()


def remove(args: argparse.Namespace) -> None:
    """Take a reviewer's or an agent's access away."""
    signoff = service()
    gone = signoff.ask(
        "update signoff.person set active = false where kind = %s and name = %s returning name", [args.kind, args.name]
    )
    signoff.close()
    sys.exit(None if gone else f"There is no {args.kind} called {args.name}")


def safe(args: argparse.Namespace) -> None:
    if not args.anyway and (found := look()[0]):
        sys.exit(
            "\n  ".join(
                ["Not starting, because the agent's login can do more than it should (--anyway starts all the same):", *found]
            )
        )


def export() -> None:
    """Send traces and metrics to a collector, if OpenTelemetry's own variable names one."""
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    try:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        sys.exit("OTEL_EXPORTER_OTLP_ENDPOINT is set, but the exporter isn't installed: pip install 'pg-signoff[otel]'")
    service = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", "pg-signoff")})
    traces = TracerProvider(resource=service)
    traces.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(traces)
    metrics.set_meter_provider(MeterProvider([PeriodicExportingMetricReader(OTLPMetricExporter())], resource=service))
    # Once uvicorn has shut down it raises the signal again.  Left alone, that ends the process before the last batch is sent.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))


def serve(args: argparse.Namespace) -> None:
    """Run the review pages, the API, and MCP over HTTP at /mcp."""
    import uvicorn

    from pg_signoff.web import create_app

    safe(args)
    export()
    signoff = Signoff(dsn("SIGNOFF_SERVER_DSN"), dsn("SIGNOFF_AGENT_DSN"), limits())
    url = os.environ.get("SIGNOFF_PUBLIC_URL", f"http://localhost:{args.port}").rstrip("/")
    uvicorn.run(create_app(signoff, url), host=args.host, port=args.port, log_level="warning")


def mcp(args: argparse.Namespace) -> None:
    """Run the MCP tools over stdio, for one agent on this computer."""
    safe(args)
    export()
    signoff = service()
    url = os.environ.get("SIGNOFF_PUBLIC_URL", "http://localhost:8000").rstrip("/")
    build(signoff, lambda: args.agent, url).run("stdio")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="pg-signoff", description="AI agents propose PostgreSQL changes. A person approves the exact rows."
    )
    commands = parser.add_subparsers(required=True, metavar="command")

    def command(f: object, name: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=(f.__doc__ or "").split("\n")[0], description=f.__doc__)
        sub.set_defaults(run=f)
        return sub

    command(install, "install").add_argument(
        "--watch", nargs="+", default=[], metavar="TABLE", help="tables agents may ask to change"
    )
    command(doctor, "doctor")
    for f, name in ((person, "add"), (remove, "remove")):
        people = command(f, name)
        people.add_argument("kind", choices=["reviewer", "agent"])
        people.add_argument("name")
    rules = command(rule, "rule")
    rules.add_argument("table")
    rules.add_argument("--approvals", type=int)
    rules.add_argument("--max-rows", type=int)
    rules.add_argument(
        "--may-differ",
        nargs="*",
        metavar="COLUMN",
        help="all the columns that aren't compared, such as last_seen_at. With none, every column is compared again",
    )
    web = command(serve, "serve")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8000)
    stdio = command(mcp, "mcp")
    stdio.add_argument("--agent", default="agent", help="the name reviewers will see")
    for starts in (web, stdio):
        starts.add_argument("--anyway", action="store_true", help="start even if the agent's role has more rights than it should")
    args = parser.parse_args(argv)
    try:
        args.run(args)
    except psycopg.Error as error:
        sys.exit(why(error))


if __name__ == "__main__":
    main()
