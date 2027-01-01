"""Installing it, and the checks for an agent's role that can do too much."""

import os
import subprocess
import sys

import psycopg
import pytest
from conftest import OWNER, make

from pg_signoff.cli import limits, main, problems


@pytest.fixture
def empty(mine, monkeypatch):
    """A database that has never heard of pg-signoff."""
    name = f"empty_{mine}"
    make(name, "create table orders (id int primary key, status text, customer int); create table secrets (id int)")
    for variable, user, password in (
        ("OWNER", "postgres", "dev"),
        ("SERVER", "signoff_server", "s"),
        ("AGENT", "signoff_agent", "a"),
    ):
        host = OWNER.split()[0]
        monkeypatch.setenv(f"SIGNOFF_{variable}_DSN", f"{host} dbname={name} user={user} password={password}")
    with psycopg.connect(f"{OWNER} dbname={name}", autocommit=True) as db:
        yield db


def run(capsys, *args):
    """The exit code or message, and what was printed."""
    try:
        main(list(args))
        code = 0
    except SystemExit as stopped:
        code = stopped.code or 0
    return code, capsys.readouterr().out


def test_from_nothing_to_a_safe_install(empty, capsys):
    code, out = run(capsys, "install", "--watch", "orders")
    assert (code, "Installed the signoff schema" in out, "Watching orders" in out) == (0, True, True)
    empty.execute("grant select, update (status) on orders to signoff_agent")
    assert run(capsys, "doctor") == (
        0,
        "Nothing found. The agent's role can only change watched tables, and only through a reviewer.\n",
    )
    code, out = run(capsys, "install", "--watch", "orders", "secrets")  # again, for one more table
    assert (code, out.startswith("Watching orders\nWatching secrets\n")) == (0, True)

    _, token = run(capsys, "add", "reviewer", "Rita")
    assert len(token.strip()) == 32
    assert (
        empty.execute(
            "select count(*) from signoff.person where token_hash = sha256(%s::bytea)", [token.strip().encode()]
        ).fetchone()[0]
        == 1
    )
    assert run(capsys, "remove", "reviewer", "Rita") == (0, "")
    assert empty.execute("select active from signoff.person").fetchone() == (False,)
    assert run(capsys, "remove", "agent", "Rita")[0] == "There is no agent called Rita"


def test_rules(empty, capsys):
    run(capsys, "install", "--watch", "orders")
    assert run(capsys, "rule", "orders", "--approvals", "2") == (0, "orders: 2 approval(s), at most 100 rows at once\n")
    assert run(capsys, "rule", "orders", "--max-rows", "5", "--may-differ", "customer") == (
        0,
        "orders: 2 approval(s), at most 5 rows at once, customer may differ\n",
    )
    assert run(capsys, "rule", "orders", "--may-differ", "custmer")[0] == 'column "custmer" of relation "orders" does not exist'
    assert "approvals_check" in run(capsys, "rule", "orders", "--approvals", "0")[0]
    assert empty.execute("select approvals, max_rows, may_differ from signoff.rule").fetchall() == [(2, 5, ["customer"])]
    assert run(capsys, "rule", "orders", "--may-differ") == (0, "orders: 2 approval(s), at most 5 rows at once\n")


def test_mistakes_are_answered_in_a_line(empty, capsys, monkeypatch):
    """And nothing is printed about roles or tables that isn't there in the end."""
    assert run(capsys, "install", "--watch", "orders", "ordres") == ('relation "ordres" does not exist', "")
    assert empty.execute("select to_regnamespace('signoff')").fetchone() == (None,)
    assert run(capsys, "doctor") == ('schema "signoff" does not exist', "")
    empty.execute(
        "create extension postgres_fdw; create server s foreign data wrapper postgres_fdw; create foreign table far (id int) server s"
    )
    code, out = run(capsys, "install", "--watch", "far")
    assert (code, out) == ("far is in another database, so what happens to it can't be checked", "")
    monkeypatch.setenv("SIGNOFF_SERVER_DSN", f"{OWNER.replace('dev', 'wrong')} dbname={empty.info.dbname}")
    code, _ = run(capsys, "add", "reviewer", "Rita")
    assert "password authentication failed" in code
    monkeypatch.setenv("SIGNOFF_OWNER_DSN", "host=127.0.0.1 port=1")
    assert "onnection refused" in run(capsys, "install")[0]


def test_it_can_be_started_as_a_module():
    bare = {name: value for name, value in os.environ.items() if not name.startswith("SIGNOFF_")}
    done = subprocess.run([sys.executable, "-m", "pg_signoff.cli", "doctor"], env=bare, capture_output=True, text=True)
    assert (done.returncode, done.stderr.strip()) == (1, "Set SIGNOFF_AGENT_DSN to a PostgreSQL connection string")


def test_the_time_limit(monkeypatch):
    assert limits().statement_ms == 5000
    monkeypatch.setenv("SIGNOFF_TIME_LIMIT", "0.5")
    assert limits().statement_ms == 500
    monkeypatch.setenv("SIGNOFF_TIME_LIMIT", "long")
    with pytest.raises(SystemExit, match="a number of seconds, and not 'long'"):
        limits()


@pytest.mark.parametrize(("mistake", "said"), [
    ("grant insert on secrets to signoff_agent", "nobody is watching: public.secrets"),
    ("grant update (id) on secrets to public", "nobody is watching: public.secrets"),
    ("alter table orders disable trigger signoff_capture; grant update on orders to signoff_agent", "nobody is watching: public.orders"),
    ("grant all on orders to signoff_agent", "trigger public.orders"),
    ("grant truncate on secrets to public", "truncate public.secrets"),
    ("create sequence s; grant all on sequence s to signoff_agent", "update public.s"),
    ("grant create on schema public to public", "create in public"),
    ("do $$ begin execute format('grant create on database %I to signoff_agent', current_database()); end $$", "create schemas"),
    ("alter table secrets owner to signoff_agent", "it owns, and so can alter: public.secrets"),
    ("create function f() returns int language sql as 'select 1'; alter function f() owner to signoff_agent", "can alter: f()"),
    ("create extension dblink", "a rollback doesn't undo: dblink"),
    ("alter role signoff_agent superuser", "superuser"),
    ("alter role signoff_agent createrole replication bypassrls", "bypass row security, create roles, replicate"),
    ("grant pg_write_all_data to signoff_agent", "act as pg_write_all_data"),
    ("grant signoff_server to signoff_agent", "act as signoff_server"),
    ("set local track_counts = off", "counting of changed rows: track_counts is off"),
    # by way of something else
    ("create view open_secrets as select * from secrets; grant insert on open_secrets to signoff_agent", "nobody is watching: public.secrets through public.open_secrets"),
    ("create table old_orders () inherits (orders); grant update (status) on orders to signoff_agent", "nobody is watching: public.old_orders through public.orders"),
    ("create function spill(n int) returns void security definer language sql as 'insert into secrets values (n)'", "somebody else's rights: spill(integer)"),
    ("create role friend; grant insert on secrets to friend; grant friend to signoff_agent", "nobody is watching: public.secrets"),
    ("create role friend; grant insert on secrets to friend; alter role signoff_agent noinherit; grant friend to signoff_agent", "nobody is watching: public.secrets"),
    ("create role friend superuser; grant friend to signoff_agent", "superuser as friend"),
    ("create role friend; alter table secrets owner to friend; grant friend to signoff_agent", "can alter: public.secrets as friend"),
])  # fmt: skip
def test_rights_the_agents_role_should_not_have(empty, capsys, mistake, said):
    run(capsys, "install", "--watch", "orders")
    assert problems(empty) == []
    with empty.transaction(force_rollback=True):  # roles are shared by every database, and other tests use these
        empty.execute(mistake)
        assert said in "\n".join(problems(empty))


def test_rights_that_do_no_harm(empty, capsys):
    run(capsys, "install", "--watch", "orders")
    with empty.transaction(force_rollback=True):
        empty.execute("""
            create role friend; grant select on orders, secrets to friend; grant friend to signoff_agent;
            create schema back; create table back.notes (id int); grant insert on back.notes to public;
            create function back.f() returns int security definer language sql as 'select 1';
            create function http_status(n int) returns text language sql as 'select n::text';
            create function is_open(n int) returns boolean stable security definer language sql as 'select exists (select from orders where id = n)';
            create view totals as select count(*) from secrets; grant insert, update, delete on totals to signoff_agent;
            create view open_orders as select * from orders where status = 'new'; grant update (status) on open_orders to signoff_agent;
            create table parts (day date) partition by range (day); create table parts_1 partition of parts default;
            select signoff.watch('parts'); grant insert on parts to signoff_agent""")
        assert problems(empty) == []
        empty.execute(
            "revoke insert on back.notes from public; revoke execute on function back.f from public; grant pg_read_all_data to signoff_agent"
        )
        assert problems(empty) == [], "which also lets it use every schema"


def test_what_people_run_into_next(empty, capsys):
    """Neither of these is unsafe, and both are baffling."""
    run(capsys, "install", "--watch", "orders")
    empty.execute("create table tickets (id serial, note text); select signoff.watch('tickets')")
    empty.execute("grant select, insert on tickets, orders to signoff_agent; alter table orders enable row level security")
    empty.execute("create policy p on orders to signoff_server using (true)")
    code, out = run(capsys, "doctor")
    assert (code, out.splitlines()[:2]) == (
        0,
        [
            "No row-level security policy is for signoff_agent, so it sees no rows in: public.orders",
            "It may add rows to a table and not use the sequence that numbers them (grant usage on the sequence): public.tickets_id_seq",
        ],
    )
    empty.execute(
        "create policy q on orders to signoff_agent using (true); grant usage on sequence tickets_id_seq to signoff_agent"
    )
    assert run(capsys, "doctor")[1].startswith("Nothing found")


def test_it_does_not_start_with_the_wrong_rights(empty, capsys, monkeypatch):
    run(capsys, "install", "--watch", "orders")
    empty.execute("grant insert on secrets to signoff_agent")
    for command in (["doctor"], ["serve"], ["mcp"]):
        assert "nobody is watching: public.secrets" in run(capsys, *command)[0]
    monkeypatch.setenv("SIGNOFF_AGENT_DSN", f"{OWNER} dbname={empty.info.dbname}")
    assert "logs in as postgres" in run(capsys, "doctor")[0]
    monkeypatch.delenv("SIGNOFF_AGENT_DSN")
    assert run(capsys, "doctor")[0] == "Set SIGNOFF_AGENT_DSN to a PostgreSQL connection string"


@pytest.mark.anyio
async def test_mcp_over_standard_input(empty, capsys, monkeypatch):
    """The command a desktop client would start."""
    from mcp import Client, StdioServerParameters

    run(capsys, "install", "--watch", "orders")
    empty.execute("grant select, update on orders to signoff_agent; insert into orders values (1, 'new', 1)")
    server = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from pg_signoff.cli import main; main()", "mcp", "--agent", "desk"],
        env=dict(os.environ),
    )
    async with Client(server) as client:
        done = await client.call_tool(
            "propose_change", {"reason": "testing", "statements": ["update orders set status = 'paid'"]}
        )
    assert done.structured_content["status"] == "waiting"
    assert empty.execute("select agent, status from signoff.change").fetchall() == [("desk", "waiting")]
