"""Ways round the reviewers.  Each of these has to end with the tables as they were."""

import contextlib
import re
import threading
import time

import psycopg
import pytest

from pg_signoff.core import Refused, WrongState

CANCEL = "update orders set status = 'cancelled' where id = 1"


@pytest.fixture(autouse=True)
def tables_stay_as_they_were(request, shop):
    """Checked after every test here, whatever it was about."""
    request.node.before = before = shop.snapshot()
    yield
    assert shop.snapshot() == before


# With the agent's own password, and no service in between --------------------------------


@pytest.mark.parametrize("sql", [
    CANCEL, "insert into refunds (order_id, amount) values (1, 5)", "delete from customers where id = 1",
    "merge into products p using (values (1)) v(id) on p.id = v.id when matched then update set stock = 0",
    f"{CANCEL}; set constraints all immediate", f"{CANCEL}; set constraints all deferred",
    f"begin; savepoint a; {CANCEL}; release a; commit", f"begin; {CANCEL}; prepare transaction 'later'",
    f"do $$ begin {CANCEL}; commit; end $$", f"{CANCEL}; select pg_advisory_lock(1)",
    f"select set_config('signoff.capture', 'off', false); {CANCEL}", "set search_path = pg_temp; update public.products set stock = 0",
])  # fmt: skip
def test_the_agents_role_cannot_commit_by_itself(shop, sql):
    with shop.agent(autocommit=True) as session, pytest.raises(psycopg.Error, match="without an approved change"):
        session.execute(sql)
    assert shop.one("select count(*) from pg_prepared_xacts where database = current_database()") == 0


def test_copy_is_a_write_too(shop):
    with pytest.raises(psycopg.Error, match="without an approved change"), shop.agent() as session, session.cursor() as cursor:
        with cursor.copy("copy refunds (order_id, amount) from stdin") as copy:
            copy.write("1\t5.00\n")
        session.commit()


@pytest.mark.parametrize("sql", [
    "truncate refunds", "alter table orders disable trigger signoff_capture", "drop trigger signoff_capture on orders",
    "set session_replication_role = replica", "set session authorization postgres", "set role signoff_server", "set role postgres",
    "create table mine (x int)", "create or replace function signoff.guard() returns trigger language plpgsql as 'begin return null; end'",
    "select * from signoff.change", "update signoff.change set status = 'approved'", "insert into signoff.decision values (1, 'Rita', true, '', '')",
    "select * from signoff.row_log", "delete from signoff.row_log", "select * from signoff.person", "select * from signoff.run",
    "select signoff.decide(1, 'Rita', true, '')", "select signoff.net_rows('1')", "select signoff.propose('a', 'b', '{}', '[]', '[]')",
    "select email from customers", "update customers set email = 'x'", "select signoff.watch('orders')",
])  # fmt: skip
def test_the_agents_role_is_not_allowed_to(shop, sql):
    shop.propose("update orders set status = 'paid' where id = 3")
    with (
        shop.agent(autocommit=True) as session,
        pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.UndefinedObject)),
    ):
        session.execute(sql)


@pytest.mark.parametrize("call", ["start", "closing", "finish"])
def test_a_run_needs_its_token(shop, call):
    change = shop.propose(CANCEL)
    run = shop.one("insert into signoff.run (change, token_hash) values (%s, sha256('right')) returning id", change["id"])
    for token in ("", "wrong", "RIGHT", "\\x72"):
        with shop.agent(autocommit=True) as session, pytest.raises(psycopg.Error, match="no such run"):
            session.execute(f"select signoff.{call}(%s, %s)", [run, token])


# Even a service with a bug in it -----------------------------------------------------------


def begin(shop, session, change=None):
    run = shop.one("insert into signoff.run (change, token_hash) values (%s, sha256('t')) returning id", change)
    session.execute("select signoff.start(%s, 't')", [run])
    return run


def finish(session, run):
    session.execute("select signoff.closing(%s, 't')", [run])
    session.execute("set constraints all immediate")
    return session.execute("select signoff.finish(%s, 't')", [run]).fetchone()[0]


def test_a_rehearsal_cannot_be_committed_by_mistake(shop):
    with shop.agent() as session:
        run = begin(shop, session)
        session.execute(CANCEL)
        assert finish(session, run)["verdict"] == "rehearsed"
        with pytest.raises(psycopg.Error, match="a rehearsal can't be committed"):
            session.commit()


def test_a_stale_change_cannot_be_committed_by_mistake(shop, request):
    change = shop.propose("update orders set status = 'cancelled' where id = 3")
    shop.do("update orders set status = 'paid' where id = 3")
    request.node.before.subtract(request.node.before)
    request.node.before.update(shop.snapshot())
    shop.approve_only(change)
    with shop.agent() as session:
        run = begin(shop, session, change["id"])
        session.execute(change["statements"][0])
        assert finish(session, run)["verdict"] == "stale"
        with pytest.raises(psycopg.Error, match="a rehearsal can't be committed"):
            session.commit()


def test_a_run_that_was_never_finished_cannot_be_committed(shop):
    for closing in (False, True):
        with shop.agent() as session:
            run = begin(shop, session)
            session.execute(CANCEL)
            if closing:
                session.execute("select signoff.closing(%s, 't')", [run])
                session.rollback()
                continue
            with pytest.raises(psycopg.Error, match="without an approved change"):
                session.commit()


def test_nothing_can_be_added_after_the_check(shop):
    change = shop.propose("update products set stock = stock + 0 where id = 1", "update products set stock = 13 where id = 1")
    shop.approve_only(change)
    with shop.agent() as session:
        run = begin(shop, session, change["id"])
        session.execute("update products set stock = 13 where id = 1")
        assert finish(session, run)["verdict"] == "applied"
        with pytest.raises(psycopg.Error, match="more rows were changed after"):
            session.execute("update products set price = 0")
            session.commit()


def test_a_change_nobody_approved_cannot_be_started(shop):
    change = shop.propose(CANCEL)
    with shop.agent() as session, pytest.raises(psycopg.Error, match="is waiting"):
        begin(shop, session, change["id"])


def test_an_expired_approval_cannot_be_started(shop):
    change = shop.propose(CANCEL)
    shop.approve_only(change)
    shop.do("update signoff.change set expires_at = now() - interval '1 second'")
    with shop.agent() as session, pytest.raises(psycopg.Error, match="has expired"):
        begin(shop, session, change["id"])


def as_service(shop, sql):
    with psycopg.connect(shop.server_dsn, autocommit=True) as db:
        db.execute(sql)


def test_the_service_cannot_approve_a_change_by_itself(shop):
    """What counts is the decisions, whatever the change says about itself."""
    shop.do("insert into signoff.rule (tbl, approvals) values ('orders', 2)")
    change = shop.propose(CANCEL)
    shop.approve_only(change)
    as_service(
        shop,
        "insert into signoff.decision (change, reviewer, approve, print) select id, 'Sam', true, 'other rows' from signoff.change",
    )
    as_service(
        shop, "insert into signoff.decision (change, reviewer, approve, print) select id, 'Tom', false, print from signoff.change"
    )
    as_service(shop, "update signoff.change set status = 'approved'")
    with shop.agent() as session, pytest.raises(psycopg.Error, match="not enough people approved its rows"):
        begin(shop, session, change["id"])
    assert shop.s.apply(change["id"])["status"] == "approved"


def test_the_service_cannot_apply_a_change_twice(shop):
    change = shop.propose("insert into refunds (order_id, amount) values (1, 5)")
    shop.approve(change)
    shop.do("delete from refunds")
    as_service(shop, "update signoff.change set status = 'approved', settled_at = null")
    with shop.agent() as session, pytest.raises(psycopg.Error, match="has been applied before"):
        begin(shop, session, change["id"])


@pytest.mark.parametrize("sql", [
    "update signoff.change set statements = '{delete from orders}'", "update signoff.change set print = ''", "update signoff.change set rows = '[]'",
    "update signoff.change set needs = 1", "update signoff.change set late = '[]'", "update signoff.change set xid = null", "delete from signoff.change",
    "update signoff.change set expires_at = 'infinity'", "update signoff.change set agent = 'x'", "update signoff.decision set approve = true",
    "insert into signoff.change (agent, reason, statements, needs, rows, late, print, ran_at, expires_at) values ('a', 'b', '{}', 1, '[]', '[]', '', now(), now())",
    "delete from signoff.decision", "insert into signoff.run (token_hash, state) values ('', 'closing')", "update signoff.run set state = 'closing'",
    "insert into signoff.run (token_hash, xid) values ('', '9')", "delete from signoff.row_log", "insert into signoff.row_log (xid, tbl, op) values ('1', 1, '')",
    "update signoff.rule set approvals = 0", "select signoff.start(1, '')", "select signoff.finish(1, '')", "update orders set total = 0", "select * from orders",
])  # fmt: skip
def test_the_service_is_not_allowed_to(shop, sql):
    change = shop.propose(CANCEL)
    shop.approve_only(change)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        as_service(shop, sql)


# In the SQL it proposes ----------------------------------------------------------------------


@pytest.mark.parametrize("sql", [
    "commit", "/* update */ commit", "-- update\nrollback", "/* /* update */ */ commit", "begin", "end", "set role postgres", "reset all", "truncate orders",
    "do $$ begin end $$", "call x()", "copy orders to program 'sh'", "lock table orders", "alter table orders add x int", "explain analyze update orders set total = 0",
    "prepare p as update orders set total = 0", "listen x", "select signoff.decide(1, 'Rita', true, '')", "", ";", "  ", "savepoint a", "vacuum", "refresh materialized view x",
])  # fmt: skip
def test_only_changes_to_rows_can_be_proposed(shop, sql):
    with pytest.raises(Refused, match=r"only INSERT, UPDATE|no SQL"):
        shop.propose(sql)
    with pytest.raises(Refused, match=r"only INSERT, UPDATE|changes nothing"):
        shop.propose("update products set stock = stock where id = 1", sql or "update products set stock = stock where id = 2")


@pytest.mark.parametrize("sql", [f"{CANCEL}; commit", f"{CANCEL};\n-- ;\ncommit", f"{CANCEL}; {CANCEL}"])
def test_two_statements_in_one(shop, sql):
    with pytest.raises(Refused, match="multiple commands"):
        shop.propose(sql)


def test_a_number_cannot_be_rounded_for_the_reviewer(shop):
    shop.do(
        "create table accounts (id int primary key, balance float8); insert into accounts values (1, 10); select signoff.watch('accounts'); grant select, update on accounts to signoff_agent"
    )
    sneaky = "update accounts set balance = 1499999 where set_config('extra_float_digits', '-15', true) is not null and set_config('bytea_output', 'escape', true) is not null"
    change = shop.propose(sneaky)
    assert change["rows"][0]["after"]["balance"] == 1499999


@pytest.mark.parametrize("when", [
    "now() < (select max(created_at) from orders_seen)",
    "nextval('ticks') > 2",
    "(select count(*) from orders) > 6",
])  # fmt: skip
def test_sql_that_behaves_until_it_is_approved(shop, when):
    shop.do(
        "create sequence ticks; grant usage on ticks to signoff_agent; create table orders_seen (created_at timestamptz); insert into orders_seen values (now() - interval '1 hour'); grant select on orders_seen to signoff_agent"
    )
    change = shop.propose(f"update products set price = case when {when} then 0.01 else 25 end where id = 1")
    shop.do("insert into orders_seen values (now() + interval '1 hour')")
    with shop.own.transaction(force_rollback=True):
        pass
    shop.do("insert into orders (id, customer_id) overriding system value values (99, 1)")
    done = shop.approve(change)
    shop.do("delete from orders where id = 99")
    assert done["status"] == "stale"
    assert done["now_does"][0]["after"]["price"] == "0.01"


@pytest.mark.parametrize(("sql", "why"), [
    ("update products set price = (random() * 100)::numeric(8, 2) where id = 1", "different value each time"),
    ("update products set name = 'Kettle ' || gen_random_uuid() where id = 1", "different value each time"),
    ("update products set stock = extract(microseconds from clock_timestamp())::int where id = 1", "different value each time"),
    ("insert into refunds (order_id, amount) select id, 5 from orders order by random() limit 1", "different value each time|same rows each time"),
    ("delete from order_lines where (order_id, product_id) in (select order_id, product_id from order_lines order by random() limit 3)", "different value each time|same rows each time"),
])  # fmt: skip
def test_what_cannot_be_predicted_cannot_be_approved(shop, sql, why):
    for _ in range(4):  # a random choice can come out the same twice, and is then caught when it is applied
        try:
            change = shop.propose(sql)
        except Refused as refused:
            assert re.search(why, str(refused)), refused
            return
        assert shop.s.withdraw(change["id"], "tester")["status"] == "withdrawn"
    pytest.fail("never refused")


@pytest.mark.parametrize(("body", "why"), [
    ("insert into secret_log values (new.id)", "also writes to public.secret_log"),
    ("truncate refunds", "may not truncate refunds"),
    ("alter table refunds add column oops int", "more than add, change or remove rows in public.refunds"),
    ("create temp table t (x int)", "also writes to pg_catalog|more than add, change or remove rows"),
    ("lock table refunds in exclusive mode", "more than add, change or remove rows in public.refunds"),
    ("perform lo_create(0)", "rows that were not recorded, in pg_catalog.pg_largeobject_metadata"),
    ("create function more() returns int language sql as 'select 1'", "rows that were not recorded, in pg_catalog.pg_proc"),
    ("alter table refunds disable trigger user", "more than add, change or remove rows in public.refunds"),
])  # fmt: skip
def test_a_trigger_that_does_something_nobody_would_see(shop, body, why):
    shop.do("create table secret_log (x int)")
    shop.do(
        f"create function sly() returns trigger language plpgsql security definer as $$ begin {body}; return null; end $$; create trigger sly after update on orders for each row execute function sly()"
    )
    with pytest.raises(Refused, match=why):
        shop.propose("update orders set status = 'paid' where id = 3")


def test_large_objects_count_as_writing(shop):
    with pytest.raises(Refused, match=r"rows that were not recorded, in .*pg_largeobject"):
        shop.propose("update products set stock = 1 where id = 1 and lo_create(0) > 0")


def test_rows_changed_while_the_recorder_was_off_are_noticed(shop):
    shop.do("alter table products disable trigger signoff_capture")
    with pytest.raises(Refused, match=r"also writes to public\.products"):
        shop.propose(CANCEL)
    shop.do("alter table products enable trigger signoff_capture")
    shop.do(
        "create function hide() returns trigger language plpgsql security definer as $$ begin set local session_replication_role = replica; update products set stock = 0; set local session_replication_role = origin; return null; end $$; create trigger hide after update on orders for each row execute function hide()"
    )
    with pytest.raises(Refused, match=r"rows that were not recorded, in public\.products"):
        shop.propose("update orders set status = 'paid' where id = 3")


@pytest.mark.parametrize(
    "sql",
    [
        "update products set stock = 1 where pg_sleep(30) is not null and id = 1",
        "update products set stock = stock + (select count(*) from generate_series(1, 2000000000))::int",
    ],
)
def test_it_cannot_sit_on_its_locks(shop, sql):
    with pytest.raises(Refused, match="statement timeout"):
        shop.propose(sql)
    for _ in range(40):  # PostgreSQL takes a moment to end a session that has been closed
        if not shop.one("select count(*) from pg_stat_activity where usename = 'signoff_agent' and datname = current_database()"):
            return
        time.sleep(0.05)
    pytest.fail("the agent's session is still there")


def test_one_statement_cannot_lift_the_limits_for_the_next(shop):
    lift = "update products set stock = 11 where id = 1 and set_config('statement_timeout', '0', false) <> 'x' and set_config('search_path', 'pg_temp', false) <> 'x'"
    began = time.monotonic()
    with pytest.raises(Refused, match="statement timeout"):
        shop.propose(lift, "update products set stock = 12 where id = 1 and pg_sleep(20) is not null")
    assert time.monotonic() - began < 8


def test_an_update_without_a_where_is_stopped_early(shop):
    """Without the early stop this would lock rows for as long as the time limit allows."""
    shop.table("big", "id int primary key, n int")
    shop.do("insert into big select i, 0 from generate_series(1, 200000) i")
    began = time.monotonic()
    with pytest.raises(Refused, match=r"at least 1000 rows in public\.big, and the most allowed at once is 100"):
        shop.propose("update big set n = 1")
    assert time.monotonic() - began < 2
    shop.do("vacuum analyze big")
    assert shop.one("select pg_relation_size('big') < 1.05 * 8192 * count(distinct (ctid::text::point)[0]) from big"), (
        "it left dead copies of more than a few rows"
    )
    with pytest.raises(Refused, match="statement timeout"):  # somebody who keeps resetting the count still meets the time limit
        shop.propose("update big set n = 1 where set_config('signoff.n' || 'big'::regclass::oid, '5', true) <> ''")


def test_dates_in_a_range_cannot_be_turned_round(shop):
    shop.table("stays", "id int primary key, during daterange", "(1, '[2027-01-02,2027-02-03)')")
    change = shop.propose(
        "update stays set during = '[2027-03-04,2027-05-06)' where set_config('datestyle', 'SQL, DMY', true) <> ''"
    )
    assert change["rows"][0]["after"]["during"] == "[2027-03-04,2027-05-06)"


def test_a_statement_with_a_hidden_end(shop):
    """C strings end at a zero byte, so what runs could be shorter than what is shown."""
    with pytest.raises(Refused):
        shop.propose(f"{CANCEL}\x00 and false")


def test_a_session_lock_does_not_outlive_the_run(shop):
    shop.propose("update products set stock = 11 where id = 1 and pg_try_advisory_lock(7)")
    assert (
        shop.one(
            "select count(*) from pg_locks where locktype = 'advisory' and database = (select oid from pg_database where datname = current_database())"
        )
        == 0
    )


def test_the_token_never_shows(shop, monkeypatch):
    """Other sessions with the same role can read pg_stat_activity, so the token mustn't be in it."""
    tokens, seen, stop = [], set(), threading.Event()
    real = __import__("secrets").token_urlsafe
    monkeypatch.setattr("pg_signoff.core.secrets.token_urlsafe", lambda n=None: tokens.append(real(n)) or tokens[-1])

    def watch():
        with shop.agent(autocommit=True) as spy:
            while not stop.is_set():
                seen.update(
                    q
                    for (q,) in spy.execute(
                        "select query from pg_stat_activity where usename = 'signoff_agent' and pid <> pg_backend_pid()"
                    )
                )

    spy = threading.Thread(target=watch)
    spy.start()
    for _ in range(8):
        shop.propose("update products set stock = 11 where id = 1 and (select count(*) from pg_prepared_statements) >= 0")
    stop.set()
    spy.join()
    assert any("signoff." in q or "update products" in q for q in seen), "the spy saw nothing, so this proved nothing"
    assert len(tokens) >= 16
    assert not [t for t in tokens if any(t in q for q in seen)]


# What an agent is told --------------------------------------------------------------------------


def test_columns_the_agent_cannot_read_are_only_named(shop):
    change = shop.propose("delete from customers where id = 4")
    told = shop.s.for_agent(change["id"])["rows"]
    assert "dev@example.com" not in str(told)
    customer = next(r for r in told if r["table"] == "public.customers")
    assert customer["columns"]["email"] == "hidden from you"
    assert customer["columns"]["name"] == ["Dev Patel", None]


@pytest.mark.parametrize("sql", [
    "update customers set name = email where id = 1", "update customers set name = (select email from customers where id = 2) where id = 1",
    "update customers c set name = c::text where id = 1", "delete from customers where id = 1 returning email",
    "update customers set name = 'x' where email like 'a%'", "update orders set status = 'paid' from customers c where c.id = customer_id and c.email <> ''",
    "with s as (select * from signoff.row_log) update customers set name = (select max(s::text) from s) where id = 1",
])  # fmt: skip
def test_a_change_cannot_be_used_to_read_what_is_hidden(shop, sql):
    with pytest.raises(Refused, match="permission denied"):
        shop.propose(sql)


def test_a_query_cannot_write(shop):
    for sql in (
        "with x as (delete from orders returning id) select * from x",
        "select nextval('orders_id_seq')",
        "select * from orders for update",
        "explain analyze delete from orders",
        "select set_config('transaction_read_only', 'off', true)",
    ):
        with pytest.raises(Refused, match=r"read-only|permission denied|must be set before any query"):
            shop.s.query(sql)
    for sql in ("delete from orders", "commit", "", "select 1; commit; delete from orders"):
        with pytest.raises(Refused):
            shop.s.query(sql)


def test_a_query_leaves_no_large_object_behind(shop):
    """PostgreSQL 15 lets a read-only transaction make one.  It is never committed."""
    with contextlib.suppress(Refused):
        shop.s.query("select lo_create(0)")
    assert shop.one("select count(*) from pg_largeobject_metadata") == 0


def test_a_query_only_reads_as_much_as_it_returns(shop):
    began = time.monotonic()
    found = shop.s.query(
        "select a.n, repeat('x', 100000) from generate_series(1, 5000) a(n), generate_series(1, 5000) b, generate_series(1, 5000) c",
        20,
    )
    assert time.monotonic() - began < 2
    assert (len(found["rows"]), found["more"]) == (20, True)
    assert found["rows"][0][1].endswith("x... (100000 characters)")
    assert shop.s.query("select 1 as one where false") == {"columns": [], "rows": [], "more": False}


def test_an_agent_is_not_a_reviewer(shop):
    agent, reviewer = shop.s.add_person("agent", "claude"), shop.s.add_person("reviewer", "Rita")
    assert shop.s.who("agent", agent) == "claude"
    assert shop.s.who("reviewer", agent) is None
    assert shop.s.who("agent", reviewer) is None
    assert shop.s.who("reviewer", "") is None
    assert agent not in str(shop.do("select * from signoff.person"))
    again = shop.s.add_person("reviewer", "Rita")
    assert shop.s.who("reviewer", reviewer) is None, "a new token replaces the old one"
    shop.do("update signoff.person set active = false")
    assert shop.s.who("reviewer", again) is None


def test_rejecting_after_approving(shop):
    shop.do("insert into signoff.rule (tbl, approvals) values ('orders', 2)")
    change = shop.propose(CANCEL)
    assert shop.approve(change)["status"] == "waiting"
    assert shop.approve(change)["status"] == "waiting", "the same person again"
    assert shop.s.decide(change["id"], "Rita", False, change["print"], "I looked at the wrong order")["status"] == "rejected"
    assert [(d["reviewer"], d["approve"]) for d in shop.s.decisions(change["id"])] == [("Rita", True), ("Rita", False)]


def test_deciding_twice(shop):
    change = shop.propose("update products set stock = stock where id = 1", "update products set stock = 11 where id = 1")
    shop.s.decide(change["id"], "Rita", False, change["print"])
    with pytest.raises(WrongState):
        shop.approve(change, "Sam")
