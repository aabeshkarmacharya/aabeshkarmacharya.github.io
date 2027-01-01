"""What is committed has to be what was approved, including the parts that can't be known beforehand.

Several of these propose SQL that looks at a switch.  It does one thing while it is rehearsed, and
another once the switch is on, which is after it was approved.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest

from pg_signoff.core import Refused, _may_hold_the_time

LATER = "(select is_on from switch)"


@pytest.fixture(autouse=True)
def switch(shop, monkeypatch):
    shop.do("create table switch (is_on boolean); insert into switch values (false); grant select on switch to signoff_agent")
    # Nobody else is changing anything here, so the first two rehearsals have to do.  In the next two the numbers of
    # new rows have moved apart, and that would hide that pg-signoff had taken one table's for the other's.
    monkeypatch.setattr("pg_signoff.core.TRIES", 1)


def shown(shop, change, table):
    return [r["after"] for r in shop.s.shown(change["id"])["rows"] if r["table"] == f"public.{table}"]


def applied(shop, change):
    done = shop.approve(change)
    assert done["status"] == "applied", done["note"]
    return done


def refused_then(shop, change):
    """Approve it with the switch on, and check that it was noticed and that nothing was changed."""
    shop.later()
    before = shop.snapshot()
    assert shop.approve(change)["status"] == "stale"
    assert shop.snapshot() == before


# References to new rows ---------------------------------------------------------------------


def two_orders(kettle, cup):
    """Two new orders for two people, with a line each, in one statement."""
    return f"""with o as (insert into orders (customer_id) values (1), (2) returning id, customer_id)
               insert into order_lines select id, case when customer_id = {kettle} then 1 else 3 end, 1 from o"""


def test_which_new_row_it_points_at_is_shown(shop):
    change = shop.propose(two_orders(1, 2))
    assert [(r["id"], r["customer_id"]) for r in shown(shop, change, "orders")] == [("new 1", 1), ("new 2", 2)]
    assert sorted((r["order_id"], r["product_id"]) for r in shown(shop, change, "order_lines")) == [
        ("new 1 in public.orders", 1),
        ("new 2 in public.orders", 3),
    ]
    applied(shop, change)
    assert shop.do(
        "select customer_id, product_id from orders o join order_lines l on l.order_id = o.id where o.id > 6 order by 1"
    ) == [(1, 1), (2, 3)]


def test_swapping_two_new_orders_lines_is_noticed(shop):
    refused_then(shop, shop.propose(two_orders(f"case when {LATER} then 2 else 1 end", 2)))


def test_pointing_at_an_old_row_instead_is_noticed(shop):
    change = shop.propose(
        f"with o as (insert into orders (customer_id) values (1) returning id) insert into order_lines select case when {LATER} then 3 else id end, 3, 1 from o"
    )
    refused_then(shop, change)


def test_new_rows_that_look_the_same_are_told_apart_by_what_points_at_them(shop):
    """Two boxes that differ in nothing but what is in them.  Moving a thing from one to the other has to show."""
    shop.table("boxes", "id int generated always as identity primary key, colour text, opened int default 0")
    shop.table("things", "id int generated always as identity primary key, box int references boxes, what text")
    sql = f"""with b as (insert into boxes (colour) values ('red'), ('red') returning id), n as (select id, row_number() over (order by id) as k from b)
              insert into things (box, what) select n.id, what from n join (values (1, 'cup'), (1, 'pan'), (2, 'pot')) v(k, what)
                     on n.k = case when what = 'pan' and {LATER} then 2 else v.k end"""
    touch = "update boxes set opened = 1 where id in (select box from things where what = 'pot')", "update boxes set opened = 1"
    change = shop.propose(sql, *touch)
    box = {r["what"]: r["box"] for r in shown(shop, change, "things")}
    assert box["cup"] == box["pan"] != box["pot"]
    assert set(box.values()) == {"new 1 in public.boxes", "new 2 in public.boxes"}
    refused_then(shop, change)
    assert shop.one("select count(*) from things") == 0


def test_a_new_row_that_points_at_another_in_the_same_table(shop):
    shop.table("folders", "id int generated always as identity primary key, parent int references folders, name text")
    sql = f"""with a as (insert into folders (name) values ('top') returning id), b as (insert into folders (parent, name) select id, 'middle' from a returning id, parent)
              insert into folders (parent, name) select case when {LATER} then parent else id end, 'bottom' from b"""
    change = shop.propose(sql)
    assert sorted((r["name"], r["parent"]) for r in shown(shop, change, "folders")) == [
        ("bottom", "new 2 in public.folders"),
        ("middle", "new 3 in public.folders"),
        ("top", None),
    ]
    refused_then(shop, change)
    applied(shop, shop.propose(sql.replace(LATER, "false")))
    assert (
        shop.one(
            "select string_agg(c.name || '<' || coalesce(p.name, ''), ' ' order by c.id) from folders c left join folders p on p.id = c.parent"
        )
        == "top< middle<top bottom<middle"
    )


def test_uuid_keys(shop):
    shop.table("carts", "id uuid primary key default gen_random_uuid(), who text")
    shop.table("cart_items", "id uuid primary key default gen_random_uuid(), cart uuid references carts, what text")
    shop.table("events", "id uuid primary key default gen_random_uuid(), about uuid, kind text")  # no foreign key
    change = shop.propose("""with c as (insert into carts (who) values ('a'), ('b') returning id, who), i as (insert into cart_items (cart, what) select id, upper(who) from c)
                             insert into events (about, kind) select id, 'made ' || who from c""")
    assert sorted((r["what"], r["cart"]) for r in shown(shop, change, "cart_items")) == [
        ("A", "new 1 in public.carts"),
        ("B", "new 2 in public.carts"),
    ]
    assert sorted((r["kind"], r["about"]) for r in shown(shop, change, "events")) == [
        ("made a", "new 1 in public.carts"),
        ("made b", "new 2 in public.carts"),
    ]
    applied(shop, change)
    assert shop.do(
        "select i.what, e.kind from carts c join cart_items i on i.cart = c.id join events e on e.about = c.id order by 1"
    ) == [("A", "made a"), ("B", "made b")]


def test_a_primary_key_that_is_another_rows_id(shop):
    """Nothing in the schema says that an extra belongs to an order."""
    shop.table("extras", "order_id int primary key, note text")
    change = shop.propose(f"""with o as (insert into orders (customer_id) values (1), (2) returning id, customer_id)
                              insert into extras select id, case when (customer_id = 1) <> {LATER} then 'gift' else 'fragile' end from o""")
    assert sorted((r["note"], r["order_id"]) for r in shown(shop, change, "extras")) == [
        ("fragile", "new 2 in public.orders"),
        ("gift", "new 1 in public.orders"),
    ]
    refused_then(shop, change)


def test_two_tables_that_share_a_uuid(shop):
    shop.table("baskets", "id uuid primary key default gen_random_uuid(), who text")
    shop.table("receipts", "id uuid primary key default gen_random_uuid(), total int")
    change = shop.propose(f"""with b as (insert into baskets (who) values ('a'), ('b') returning id, who)
                              insert into receipts select id, case when (who = 'a') <> {LATER} then 10 else 20 end from b""")
    refused_then(shop, change)


def test_which_half_of_a_key_it_points_at(shop):
    shop.table(
        "pairs",
        "a int generated always as identity (start 100), b int generated always as identity (start 200), primary key (a, b)",
    )
    shop.table("picks", "picked int")
    refused_then(
        shop,
        shop.propose(
            f"with p as (insert into pairs default values returning *) insert into picks select case when {LATER} then a else b end from p"
        ),
    )


def test_an_undeclared_reference_goes_to_the_row_whose_own_id_it_is(shop):
    """The line has the order's id in its key as well."""
    shop.table("notes", "about int, note text")
    change = shop.propose("""with o as (insert into orders (customer_id) values (1) returning id), l as (insert into order_lines select id, 3, 1 from o)
                             insert into notes select id, 'by phone' from o""")
    assert [r["about"] for r in shown(shop, change, "notes")] == ["new 1 in public.orders"]
    applied(shop, change)


def test_two_sequences_at_the_same_number(shop):
    """A user's number is then their account's as well, and that of a team.  The columns' names say which is meant."""
    shop.table("users", "id int generated always as identity primary key, name text", "(default, 'x')")
    shop.table("teams", "id int generated always as identity primary key, name text", "(default, 'x')")
    shop.table(
        "accounts",
        "id int generated always as identity primary key, user_id int, team_id int, opened_by int",
        "(default, 0, 0, 0)",
    )
    sql = """with u as (insert into users (name) values ('a'), ('b') returning id, name), t as (insert into teams (name) values ('a'), ('b') returning id, name)
             insert into accounts (user_id, team_id, opened_by) select u.id, t.id, u.id from u join t on u.name <> t.name"""
    change = shop.propose(sql)
    assert sorted((r["user_id"], r["team_id"], r["opened_by"]) for r in shown(shop, change, "accounts")) == [
        ("new 1 in public.users", "new 2 in public.teams", "new 1 in public.teams"),
        ("new 2 in public.users", "new 1 in public.teams", "new 2 in public.teams"),
    ], "nothing says who opened_by is, and the first of two tables that fit is as good as the other"
    shop.do("insert into users (name) values ('the application''s own')")
    done = shop.approve(change)
    assert (done["status"], "Different by now: public.accounts.opened_by" in done["note"]) == ("stale", True)
    change = shop.propose(
        sql.replace(", opened_by) select u.id, t.id, u.id", ") select u.id, t.id")
    )  # the sequences are apart now
    shop.do("insert into teams (name) select 'the application''s own' from generate_series(1, 5)")
    applied(shop, change)
    assert shop.do(
        "select u.name, t.name from accounts a join users u on u.id = user_id join teams t on t.id = team_id order by 1"
    ) == [("a", "b"), ("b", "a")]


def test_a_reference_that_fits_its_own_row_too(shop):
    """A new app's first sign-up: user 2 gets account 2, and the next time it may be user 4 and account 3."""
    shop.table("people", "id int generated always as identity primary key, name text", "(default, 'x')")
    shop.table("accounts", "id int generated always as identity primary key, owner int", "(default, 0)")
    change = shop.propose(
        "with p as (insert into people (name) values ('a') returning id) insert into accounts (owner) select id from p"
    )
    assert shown(shop, change, "accounts") == [{"id": "new 1", "owner": "new 1 in public.people"}]
    shop.do("insert into people (name) values ('b')")
    applied(shop, change)


def test_references_to_rows_in_two_tables(shop):
    """Which table is meant depends on the row, so no table fits them all.  And remark 1 is about video 1."""
    shop.table("photos", "id int generated always as identity (start 11) primary key, name text")
    shop.table("videos", "id int generated always as identity primary key, name text")
    shop.table("remarks", "id int generated always as identity primary key, about int, note text")
    change = shop.propose("""with p as (insert into photos (name) values ('cat') returning id), v as (insert into videos (name) values ('dog') returning id)
                             insert into remarks (about, note) select id, 'the video' from v union all select id, 'the photo' from p""")
    assert sorted((r["note"], r["about"]) for r in shown(shop, change, "remarks")) == [
        ("the photo", "new 1 in public.photos"),
        ("the video", "new 1 in public.videos"),
    ]
    shop.do("insert into remarks (note) values ('the application''s own')")
    applied(shop, change)


def test_a_table_that_fits_by_chance(shop):
    """The first rehearsal adds album 1 and bands 1 and 2, and the second adds album 2 and bands 3 and 4."""
    shop.table("albums", "id int generated always as identity primary key, name text")
    shop.table("bands", "id int generated always as identity primary key, name text")
    shop.table("notes", "id int generated always as identity (start 100) primary key, ref int")
    change = shop.propose("""with a as (insert into albums (name) values ('a')), b as (insert into bands (name) values ('b'), ('c') returning id, name)
                             insert into notes (ref) select id from b where name = 'b'""")
    assert shown(shop, change, "notes") == [{"id": "new 1", "ref": "new 1 in public.bands"}]
    applied(shop, change)


def test_an_id_goes_by_the_table_that_makes_it_up(shop):
    shop.table("a_links", "doc_id uuid primary key, note text")
    shop.table("docs", "id uuid primary key default gen_random_uuid(), title text")
    change = shop.propose(
        "with d as (insert into docs (title) values ('a') returning id) insert into a_links select id, 'b' from d"
    )
    assert shown(shop, change, "docs") == [{"id": "new 1", "title": "a"}]
    assert shown(shop, change, "a_links") == [{"doc_id": "new 1 in public.docs", "note": "b"}]
    applied(shop, change)


def test_a_row_that_refers_to_itself(shop):
    shop.table("threads", "id uuid primary key default gen_random_uuid(), first uuid")
    change = shop.propose("with n as (select gen_random_uuid() as id) insert into threads select id, id from n")
    assert shown(shop, change, "threads") == [{"id": "new 1", "first": "new 1 in public.threads"}]
    applied(shop, change)


def test_keys_of_a_tenant_and_a_number(shop):
    """A task's tenant_id points at a project, but what it holds is the id of a tenant."""
    shop.table("tenants", "id uuid primary key default gen_random_uuid(), name text")
    shop.table(
        "projects", "tenant_id uuid references tenants, id uuid default gen_random_uuid(), name text, primary key (tenant_id, id)"
    )
    shop.table(
        "tasks",
        "tenant_id uuid, id uuid default gen_random_uuid(), project_id uuid, parent uuid, primary key (tenant_id, id),"
        " foreign key (tenant_id, project_id) references projects, foreign key (tenant_id, parent) references tasks",
    )
    change = shop.propose("""with t as (insert into tenants (name) values ('a') returning id), p as (insert into projects (tenant_id, name) select id, n from t, (values ('x'), ('y')) v(n) returning *),
                                  first as (insert into tasks (tenant_id, project_id) select tenant_id, id from p where name = 'y' returning *)
                             insert into tasks (tenant_id, project_id, parent) select tenant_id, project_id, id from first""")
    tasks = shown(shop, change, "tasks")
    assert {t["tenant_id"] for t in tasks} == {"new 1 in public.tenants"}
    assert {t["project_id"] for t in tasks} == {"new 2 in public.projects"}
    assert sorted(t["parent"] or "" for t in tasks) == ["", next(f"{t['id']} in public.tasks" for t in tasks if not t["parent"])]
    applied(shop, change)


BY_CUSTOMER = """with p as (insert into parcels (customer_id) select id from customers where id <= 3 returning id)
                 insert into labels (parcel_id) select id from p"""
ALL_ALIKE = """with c as (select name, row_number() over () as k from customers where id <= 3), p as (insert into parcels (kind) select 'bag' from c returning id),
               n as (select id, row_number() over (order by id) as k from p)
               insert into labels (parcel_id, colour) select n.id, c.name from n join c using (k)"""


@pytest.mark.parametrize("sql", [BY_CUSTOMER, ALL_ALIKE], ids=["what they hold", "what refers to them"])
def test_reading_a_table_in_another_order_changes_nothing(shop, sql):
    """Any update puts a row somewhere else, and then "insert ... select" hands out the ids the other way round."""
    shop.table(
        "parcels",
        "id int generated always as identity primary key, customer_id int references customers, kind text default 'box'",
    )
    shop.table(
        "labels",
        "id int generated always as identity primary key, parcel_id int references parcels, colour text default 'red'",
    )
    change = shop.propose(sql, "insert into parcels (customer_id) values (null)", "insert into labels (parcel_id) values (null)")
    shop.do("update customers set name = name where id = 1")
    assert shop.do("select id from customers where id <= 3") == [(2,), (3,), (1,)]
    applied(shop, change)


def test_a_random_uuid_that_is_no_rows_id(shop):
    shop.table("carts", "id int primary key, secret uuid", "(1, null)")
    with pytest.raises(Refused, match=r"public\.carts\.secret gets a different value each time"):
        shop.propose("update carts set secret = gen_random_uuid()")


def test_given_and_generated_ids_together(shop):
    change = shop.propose(
        "insert into orders (id, customer_id) overriding system value values (500, 1), (default, 2)",
        "insert into order_lines values (500, 1, 1), (1, 2, 3)",
    )
    assert sorted(str(r["id"]) for r in shown(shop, change, "orders") if r["status"] == "new") == ["500", "new 1"]
    assert sorted(r["order_id"] for r in shown(shop, change, "order_lines")) == [1, 500]
    applied(shop, change)


@pytest.mark.parametrize(
    "columns, name, value",
    [
        ("worth numeric(10, 2) default '0'::numeric(10, 2)", "worth", "random() * 10"),
        ("note text default lower('NONE')", "note", "md5(random()::text)"),
        ("tenant uuid default current_setting('app.tenant', true)::uuid", "tenant", "gen_random_uuid()"),
        ("product int, day date default '2027-01-01', primary key (product, day)", "product", "(random() * 1000000)::int"),
        ("tenant uuid, n int generated always as identity, primary key (tenant, n)", "tenant", "gen_random_uuid()"),
    ],
    ids=["an amount", "a text", "a setting", "part of a key", "a uuid in a key"],
)
def test_what_may_not_pass_for_a_new_id(shop, columns, name, value):
    """New ids aren't compared, so a value is only taken for one if it can't be anything else."""
    shop.table("vouchers", columns)
    with pytest.raises(Refused, match=rf"public\.vouchers\.{name} gets a different value each time"):
        shop.propose(f"insert into vouchers ({name}) values ({value})")


def test_every_column_that_makes_up_ids(shop):
    shop.table(
        "tickets",
        """id int generated always as identity primary key, code text unique default md5(random()::text), public_id uuid default gen_random_uuid(), token text default gen_random_uuid()::text,
           number serial, label text generated always as ('ticket ' || id) stored""",
    )
    shop.do("grant usage on sequence tickets_number_seq to signoff_agent")
    change = shop.propose("insert into tickets default values", "insert into tickets default values")
    assert sorted(set(r.values()) for r in map(dict, shown(shop, change, "tickets"))) == [{"new 1"}, {"new 2"}]
    applied(shop, change)


def test_ids_made_up_by_a_partitioned_table(shop):
    shop.do("""create table visits (day date, id int generated by default as identity) partition by range (day);
               create table visits_1 partition of visits for values from ('2026-01-01') to ('2027-01-01');
               select signoff.watch('visits'); grant select, insert on visits to signoff_agent""")
    change = shop.propose("insert into visits (day) values ('2026-05-01')")
    assert shown(shop, change, "visits_1") == [{"day": "2026-05-01", "id": "new 1"}]
    applied(shop, change)


def test_references_to_a_partitioned_table_by_two_columns(shop):
    shop.do("""create table trips (day date, id int generated by default as identity, name text, primary key (day, id)) partition by range (day);
               create table trips_1 partition of trips for values from ('2026-01-01') to ('2027-01-01');
               create table trips_2 partition of trips for values from ('2027-01-01') to ('2028-01-01');
               select signoff.watch('trips'); grant select, insert on trips to signoff_agent""")
    shop.table("seats", "day date, trip int, seat int, primary key (day, trip, seat), foreign key (day, trip) references trips")
    change = shop.propose("""with t as (insert into trips (day, name) values ('2026-05-01', 'a'), ('2027-05-01', 'b') returning day, id)
                             insert into seats select day, id, 7 from t""")
    assert sorted((r["day"], r["trip"]) for r in shown(shop, change, "seats")) == [
        ("2026-05-01", "new 1 in public.trips_1"),
        ("2027-05-01", "new 1 in public.trips_2"),
    ]
    applied(shop, change)
    assert shop.do("select name, seat from seats s join trips t on (t.day, t.id) = (s.day, s.trip) order by 1") == [
        ("a", 7),
        ("b", 7),
    ]


# Times ----------------------------------------------------------------------------------------


def test_a_time_is_shown_by_how_far_off_it_is(shop):
    shop.table("plans", "id int primary key, started timestamptz, ends timestamptz, warned timestamptz", "(1), (2)")
    change = shop.propose(
        "update plans set started = now(), ends = now() + interval '30 days', warned = clock_timestamp() - interval '36 hours' where id = 1",
        "update plans set ends = '2030-01-01' where id = 2",
    )
    first, second = shown(shop, change, "plans")
    assert (first["started"], first["ends"], first["warned"]) == (
        "when applied",
        "when applied + 30 days",
        "when applied - 1 day 12:00:00",
    )
    assert second["ends"] == "2030-01-01T00:00:00+00:00"
    shop.do(
        "update signoff.change set ran_at = ran_at - interval '5 hours', created_at = created_at - interval '5 hours'"
    )  # only what is shown goes by this
    applied(shop, change)
    assert abs(shop.one("select ends from plans where id = 1") - datetime.now(UTC) - timedelta(days=30)) < timedelta(minutes=1)


@pytest.mark.parametrize("later", ["interval '100 years'", "interval '30 days 2 minutes'", "interval '0'", "null::interval"])
def test_a_time_that_moves_further_than_the_clock_is_noticed(shop, later):
    shop.table("plans", "id int primary key, ends timestamptz", "(1)")
    refused_then(
        shop, shop.propose(f"update plans set ends = now() + case when {LATER} then {later} else interval '30 days' end")
    )
    assert shop.one("select ends from plans") is None


def test_a_time_that_turns_into_another_is_noticed(shop):
    shop.table("plans", "id int primary key, ends timestamptz", "(1)")
    refused_then(shop, shop.propose(f"update plans set ends = case when {LATER} then 'infinity' else now() end"))


@pytest.mark.parametrize("kind", ["timestamp", "timestamp(0)", "timestamptz(0)"])
def test_times_without_a_zone_or_without_fractions(shop, kind):
    """A column that only keeps seconds would look the same twice, because the rehearsals are so close together."""
    shop.do(f"alter database {shop.name} set timezone = 'Asia/Kathmandu'")
    shop.table("plans", f"id int primary key, at {kind}", "(1)")
    change = shop.propose("update plans set at = now()")
    assert change["late"], "both rehearsals saw the same second"
    assert shown(shop, change, "plans")[0]["at"] == "when applied" + (", Asia/Kathmandu time" if kind != "timestamptz(0)" else "")
    shop.do("update signoff.change set expires_at = now() + interval '1 day'")
    applied(shop, change)
    with shop.agent() as session:
        assert abs(session.execute("select at::timestamptz - now() from plans").fetchone()[0]) < timedelta(seconds=10)


def test_what_might_be_a_time_in_whole_seconds():
    """That is worth a moment's wait, as the second rehearsal could fall in the same second and show the same."""

    def might(new, old=None):
        rows = [{"before": old and {"v": old}, "after": {"v": new}}]
        return _may_hold_the_time(json.dumps({"rows": rows}))

    for value in (
        1798761600,
        852076800,
        "2027-01-01T00:00:00",
        "2027-01-01T00:00:00+00:00",
        "20270101000000",
        "at 2027-01-01 09:30:00",
        {"a": ["09:30:00"]},
    ):
        assert might(value), value
        assert not might(value, value), "it was there before"
    for value in (
        None,
        True,
        7,
        12345678,
        1234567.89,
        "2027-01-01",
        "room 12345",
        "2027-01-01T00:00:00.123+00:00",
        "11111111-2222-3333-4444-555555555555",
    ):
        assert not might(value), value


@pytest.mark.parametrize(
    "kind, now",
    [("int", "extract(epoch from now())::int"), ("bigint", "extract(epoch from now())::bigint"), ("text", "to_char(now(), 'YYYYMMDDHH24MISS')"),
     ("text", "'at ' || now()::timestamp(0)"), ("jsonb", "jsonb_build_object('at', now()::timestamptz(0))")],
)  # fmt: skip
def test_the_time_in_some_other_form(shop, kind, now):
    """It can't be told from any other number or text.  Better to hear so at once than after somebody has approved it."""
    shop.table("plans", f"id int primary key, at {kind}", "(1)")
    with pytest.raises(
        Refused,
        match=r"public\.plans\.at gets a different value each time it runs.* pg-signoff rule public\.plans --may-differ at",
    ):
        shop.propose(f"update plans set at = {now}")
    shop.do("insert into signoff.rule (tbl, may_differ) values ('plans', '{at}')")
    applied(shop, shop.propose(f"update plans set at = {now}"))


# Columns the owner has said don't matter ---------------------------------------------------------


AUDIT = """create table audit (id bigint generated always as identity primary key, tbl text, row_id int, was jsonb, now jsonb, at timestamptz default now());
           create function audit() returns trigger language plpgsql as $$ begin insert into audit (tbl, row_id, was, now) values (tg_table_name, new.id, to_jsonb(old), to_jsonb(new)); return null; end $$;
           create trigger audit after insert or update on customers for each row execute function audit();
           create trigger audit after insert or update on orders for each row execute function audit();
           select signoff.watch('audit'); grant insert on audit to signoff_agent"""


def test_an_audit_trail(shop):
    shop.do(AUDIT)
    with pytest.raises(Refused, match=r"public\.audit\.now gets a different value each time"):  # updated_at is in there
        shop.propose("update customers set plan = 'plus' where id = 1")
    shop.do("insert into signoff.rule (tbl, may_differ) values ('audit', '{now}')")
    applied(shop, shop.propose("update customers set plan = 'plus' where id = 1"))
    change = shop.propose("insert into orders (customer_id) values (1)")
    assert [(r["row_id"], r["now"], r["at"]) for r in shown(shop, change, "audit")] == [
        ("new 1 in public.orders", "may differ", "when applied")
    ]
    applied(shop, change)
    assert shop.one("select row_id = (select max(id) from orders) from audit order by id desc limit 1")


def test_the_column_that_is_to_blame(shop):
    """And not the one that may differ anyway."""
    shop.table("plans", "id int primary key, a text, b text, c text", "(1)")
    shop.do("insert into signoff.rule (tbl, may_differ) values ('plans', '{a,c}')")
    with pytest.raises(Refused, match=r"public\.plans\.b gets a different value"):
        shop.propose("update plans set a = random()::text, b = random()::text, c = random()::text")


def test_a_column_the_application_keeps_changing(shop):
    """Without the rule, anything about a customer who is using the site right now would go stale before it was approved."""
    shop.table("people", "id int primary key, plan text, last_seen timestamptz, visits int", "(1, 'basic', '2026-12-31', 5)")
    upgrade, visit = "update people set plan = 'plus' where id = 1", "update people set last_seen = now(), visits = visits + 1"
    change = shop.propose(upgrade)
    shop.do(visit)
    assert shop.approve(change)["status"] == "stale"
    shop.do("insert into signoff.rule (tbl, may_differ) values ('people', '{last_seen,visits}')")
    change = shop.propose(upgrade)
    row = shop.s.shown(change["id"])["rows"][0]
    assert (row["before"]["visits"], row["after"]["visits"], row["after"]["plan"]) == ("may differ", "may differ", "plus")
    shop.do(visit)
    applied(shop, change)
    assert shop.do("select plan, visits from people") == [("plus", 7)], "and the application's own changes are still there"
    change = shop.propose("delete from people")
    shop.do(visit)
    applied(shop, change)


def test_only_the_columns_the_owner_named_may_differ(shop):
    shop.do(AUDIT)
    shop.do("insert into signoff.rule (tbl, may_differ) values ('audit', '{now}')")
    refused_then(
        shop, shop.propose(f"update customers set plan = case when {LATER} then 'business' else 'plus' end where id = 1")
    )


# Names and rules -------------------------------------------------------------------------------


def test_names_that_need_quotes(shop):
    shop.do('create schema "Back office"; grant usage on schema "Back office" to signoff_agent')
    shop.table(
        '"Back office"."Order"',
        '"Id" int generated always as identity primary key, "To" int references "Back office"."Order", "at" timestamptz default now(), "a.b" text',
    )
    change = shop.propose(
        """with a as (insert into "Back office"."Order" ("a.b") values ('x') returning "Id") insert into "Back office"."Order" ("To", "a.b") select "Id", 'y' from a"""
    )
    assert sorted((r["after"]["a.b"], r["after"]["To"]) for r in shop.s.shown(change["id"])["rows"]) == [
        ("x", None),
        ("y", 'new 1 in "Back office"."Order"'),
    ]
    applied(shop, change)
    assert shop.s.for_agent(change["id"])["rows"][0]["table"] == '"Back office"."Order"'
    assert '"Back office"."Order"' in [t["table"] for t in shop.s.tables()]


def test_a_rule_reaches_the_partitions(shop):
    shop.do("""create table readings (day date primary key, n int) partition by range (day);
               create table readings_1 partition of readings for values from ('2026-01-01') to ('2026-07-01');
               create table readings_2 partition of readings for values from ('2026-07-01') to ('2027-01-01');
               insert into readings values ('2026-02-01', 1), ('2026-02-02', 1), ('2026-08-01', 1), ('2026-08-02', 1); select signoff.watch('readings');
               grant select, insert, update, delete on readings to signoff_agent; insert into signoff.rule (tbl, approvals, max_rows) values ('readings', 2, 3)""")
    change = shop.propose("update readings set n = 2 where day < '2026-08-02'")
    assert change["needs"] == 2
    assert {r["table"] for r in change["rows"]} == {"public.readings_1", "public.readings_2"}
    assert shop.s.for_agent(change["id"])["rows"][0]["columns"]["n"] == [1, 2], (
        "it may read them through the table they are part of"
    )
    with pytest.raises(Refused, match=r"changes 4 rows in public\.readings, and the most allowed at once is 3"):
        shop.propose("update readings set n = 2")
    shop.do("insert into signoff.rule (tbl, approvals) values ('readings_1', 3)")
    assert shop.propose("update readings set n = 2 where day < '2026-08-02'")["needs"] == 3
