"""What happens to a change, from being proposed to being settled."""

import time

import psycopg
import pytest

from pg_signoff.core import Refused, WrongState, first_word


def row(change, table, **key):
    found = [r for r in change["rows"] if r["table"] == f"public.{table}" and (r["key"] or {}).items() >= key.items()]
    assert len(found) == 1, found
    return found[0]


def test_proposing_changes_nothing(shop):
    before = shop.snapshot()
    change = shop.propose("update orders set status = 'cancelled' where id = 1")
    assert change["status"] == "waiting"
    assert shop.snapshot() == before
    assert shop.one("select count(*) from signoff.row_log") == 0


def test_approving_commits_exactly_what_was_shown(shop):
    change = shop.propose("update customers set name = 'Asha Lama' where id = 1")
    before = shop.snapshot()
    done = shop.approve(change)
    assert done["status"] == "applied"
    gone, came = before - shop.snapshot(), shop.snapshot() - before
    assert len(gone) == len(came) == 1
    assert '"Asha Lama"' in next(iter(came))[1]


def test_a_trigger_that_writes_elsewhere_is_shown(shop):
    change = shop.propose("update orders set status = 'cancelled' where id = 1")
    assert {r["table"] for r in change["rows"]} == {"public.orders", "public.products"}
    kettle = row(change, "products", id=1)
    assert (kettle["before"]["stock"], kettle["after"]["stock"]) == (12, 13)


def test_a_cascade_is_shown(shop):
    change = shop.propose("delete from customers where id = 4")
    assert sorted((r["table"], r["after"]) for r in change["rows"]) == [
        ("public.customers", None),
        *[("public.order_lines", None)] * 3,
        *[("public.orders", None)] * 2,
    ]
    shop.approve(change)
    assert shop.one("select count(*) from orders where customer_id = 4") == 0


def test_a_trigger_that_waits_until_commit_is_shown(shop):
    change = shop.propose("insert into order_lines values (3, 1, 1)")
    order = row(change, "orders", id=3)
    assert (order["before"]["total"], order["after"]["total"]) == ("18.00", "42.50")
    assert shop.approve(change)["status"] == "applied"
    assert str(shop.one("select total from orders where id = 3")) == "42.50"


def test_new_ids_and_times_go_by_a_name_until_they_are_known(shop):
    change = shop.propose(
        "with o as (insert into orders (customer_id) values (2) returning id) insert into order_lines select id, 3, 2 from o"
    )
    line, order = shop.s.shown(change["id"])["rows"]
    assert (order["key"], order["after"]["id"], order["after"]["placed_at"]) == ({"id": "new 1"}, "new 1", "when applied")
    assert (line["after"]["order_id"], line["after"]["product_id"]) == ("new 1 in public.orders", 3)
    done = shop.approve(change)
    assert done["status"] == "applied"
    line, order = shop.s.shown(change["id"])["rows"]
    assert isinstance(order["after"]["id"], int)
    assert line["after"]["order_id"] == order["after"]["id"]
    assert shop.do("select customer_id, total::text from orders where id = %s", order["after"]["id"]) == [(2, "8.50")]


def test_several_statements_succeed_or_fail_together(shop):
    change = shop.propose("update products set stock = stock - 2 where id = 3", "insert into order_lines values (3, 3, 2)")
    assert shop.approve(change)["status"] == "applied"
    assert shop.one("select stock from products where id = 3") == 78
    with pytest.raises(Refused, match="products_stock_check"):
        shop.propose("update products set stock = 0 where id = 1", "update products set stock = -1 where id = 2")


def test_changes_that_cancel_out_are_not_a_change(shop):
    with pytest.raises(Refused, match="changes nothing"):
        shop.propose("update products set stock = stock + 1 where id = 1", "update products set stock = stock - 1 where id = 1")


def test_swapping_two_rows_is_shown_as_it_ends_up(shop):
    shop.do(
        "create table seats (id int primary key deferrable initially deferred, who text); insert into seats values (1, 'a'), (2, 'b'); select signoff.watch('seats'); grant select, update on seats to signoff_agent"
    )
    change = shop.propose("update seats set id = 3 - id")
    assert [(r["key"]["id"], r["before"]["who"], r["after"]["who"]) for r in change["rows"]] == [(1, "a", "b"), (2, "b", "a")]
    assert shop.approve(change)["status"] == "applied"


def test_someone_else_got_there_first(shop):
    change = shop.propose("update orders set status = 'cancelled' where id = 3")
    shop.do("update orders set status = 'paid' where id = 3")
    before = shop.snapshot()
    done = shop.approve(change)
    assert done["status"] == "stale"
    assert shop.snapshot() == before
    assert [r["before"]["status"] for r in done["now_does"] if r["table"] == "public.orders"] == ["paid"]
    assert done["note"] == "it no longer does what was approved. Different by now: public.orders.status"


def test_one_row_more_than_was_approved_is_stale(shop):
    change = shop.propose("update orders set status = 'refunded' where status = 'paid'")
    shop.do("insert into orders (customer_id, status) values (5, 'paid')")
    done = shop.approve(change)
    assert (done["status"], done["note"].split("now: ")[1]) == ("stale", "the rows it changes in public.orders")
    assert shop.one("select count(*) from orders where status = 'refunded'") == 0


def test_an_unrelated_change_does_not_matter(shop):
    change = shop.propose("update orders set status = 'paid' where id = 3")
    shop.do("update products set stock = 1")
    assert shop.approve(change)["status"] == "applied"


def test_a_rule_broken_only_at_the_end_fails_cleanly(shop):
    change = shop.propose("insert into order_lines values (3, 1, 1)")
    shop.do("insert into order_lines values (3, 1, 9)")
    done = shop.approve(change)
    assert done["status"] == "failed"
    assert "duplicate key" in done["note"]


def test_rejecting(shop):
    change = shop.propose("delete from refunds", "update orders set status = 'paid' where id = 3")
    done = shop.s.decide(change["id"], "Rita", False, change["print"], "Ask Bikash first")
    assert (done["status"], done["note"]) == ("rejected", "Ask Bikash first")
    with pytest.raises(WrongState, match="already rejected"):
        shop.approve(change)
    assert shop.one("select status from orders where id = 3") == "new"


def test_two_people_when_the_table_says_two(shop):
    shop.do("insert into signoff.rule (tbl, approvals) values ('products', 2)")
    change = shop.propose("update orders set status = 'cancelled' where id = 1")  # reaches products only through a trigger
    assert change["needs"] == 2
    assert shop.approve(change)["status"] == "waiting"
    assert shop.approve(change)["status"] == "waiting", "the same person twice"
    assert shop.one("select status from orders where id = 1") == "paid"
    assert shop.approve(change, "Sam")["status"] == "applied"


def test_an_approval_is_for_the_rows_that_were_on_the_screen(shop):
    change = shop.propose("update orders set status = 'paid' where id = 3")
    with pytest.raises(WrongState, match="aren't the rows"):
        shop.s.decide(change["id"], "Rita", True, "0" * 64)
    assert shop.s.get(change["id"])["status"] == "waiting"


def test_a_change_expires(shop):
    change = shop.propose("update orders set status = 'paid' where id = 3")
    shop.do("update signoff.change set expires_at = now() - interval '1 minute'")
    assert shop.approve(change)["status"] == "expired"
    assert shop.s.decisions(change["id"]) == [], "it was too late to decide"
    assert shop.s.get(change["id"])["status"] == "expired"
    assert shop.one("select status from orders where id = 3") == "new"


def test_withdrawing_is_only_for_the_agent_that_proposed_it(shop):
    change = shop.propose("update orders set status = 'paid' where id = 3")
    with pytest.raises(WrongState):
        shop.s.withdraw(change["id"], "somebody else")
    assert shop.s.get(change["id"])["status"] == "waiting"
    assert shop.s.withdraw(change["id"], "tester")["status"] == "withdrawn"
    with pytest.raises(WrongState, match="already withdrawn"):
        shop.approve(change)


def test_applying_again_does_nothing(shop):
    change = shop.propose("update products set stock = stock + 1 where id = 1")
    shop.approve(change)
    assert shop.s.apply(change["id"])["status"] == "applied"
    assert shop.s.resume() == []
    assert shop.one("select stock from products where id = 1") == 13


def test_what_was_approved_and_never_applied_is_picked_up(shop):
    change = shop.propose("update products set stock = stock + 1 where id = 1")
    shop.approve_only(change)
    assert [c["status"] for c in shop.s.resume()] == ["applied"]
    assert shop.one("select stock from products where id = 1") == 13
    assert shop.s.get(change["id"])["status"] == "applied"


def test_a_row_locked_by_somebody_else_is_tried_again_later(shop):
    change = shop.propose("update products set stock = 0 where id = 1")
    with psycopg.connect(shop.owner_dsn) as busy:
        busy.execute("select * from products where id = 1 for update")
        assert shop.approve(change)["status"] == "approved", "not applied, and not given up on"
        busy.rollback()
    assert [c["status"] for c in shop.s.resume()] == ["applied"]


def test_an_approval_does_not_last_for_ever(shop):
    change = shop.propose("update products set stock = 0 where id = 1")
    with psycopg.connect(shop.owner_dsn) as busy:
        busy.execute("select * from products where id = 1 for update")
        assert shop.approve(change)["status"] == "approved"
    shop.do("update signoff.change set expires_at = now() - interval '1 second'")
    assert [c["status"] for c in shop.s.resume()] == ["expired"]
    assert shop.one("select stock from products where id = 1") == 12


def test_a_change_that_takes_too_long_is_given_up_on(shop):
    shop.do("create table nap (s float); insert into nap values (0); grant select on nap to signoff_agent")
    change = shop.propose("update products set stock = 0 where id = 1 and (select pg_sleep(s) from nap) is not null")
    shop.do("update nap set s = 30")
    done = shop.approve(change)
    assert (done["status"], "statement timeout" in done["note"]) == ("failed", True)
    assert shop.s.resume() == []


def test_more_rows_than_allowed(shop):
    shop.do("insert into signoff.rule (tbl, max_rows) values ('customers', 2)")
    with pytest.raises(Refused, match=r"changes 5 rows in public\.customers, and the most allowed at once is 2"):
        shop.propose("update customers set plan = 'plus' where plan <> 'plus'", "update customers set name = upper(name)")


def test_the_log_is_what_was_committed(shop):
    shop.approve(shop.propose("delete from customers where id = 4"))
    stale = shop.propose("update orders set status = 'cancelled' where id = 3")
    shop.do("update orders set status = 'paid' where id = 3")
    shop.approve(stale)
    assert shop.do("select op, count(*) from signoff.row_log group by op") == [("DELETE", 6)]
    assert shop.one("select count(distinct l.xid) from signoff.row_log l join signoff.change c using (xid)") == 1


def test_amounts_are_shown_to_the_last_digit(shop):
    shop.do(
        "create table big (id int primary key, n numeric, i bigint, f float8); insert into big values (1, 12345678901234567890.10, 9007199254740993, 0.1); select signoff.watch('big'); grant select, update on big to signoff_agent"
    )
    change = shop.propose("update big set n = n + 0.05, i = i + 1")
    after = change["rows"][0]["after"]
    assert (after["n"], after["i"], after["f"]) == ("12345678901234567890.15", 9007199254740994, "0.1")
    assert shop.approve(change)["status"] == "applied"


def test_a_number_written_another_way_is_a_change(shop):
    shop.table("rates", "id int primary key, n numeric", "(1, 24.5)")
    change = shop.propose("update rates set n = 24.50")
    assert [(r["before"]["n"], r["after"]["n"]) for r in change["rows"]] == [("24.5", "24.50")]
    shop.approve(change)
    assert shop.one("select n::text from rates") == "24.50"


def test_json_null_is_not_an_empty_column(shop):
    shop.table(
        "docs", "id int primary key, j jsonb, k json", "(1, null, null), (2, 'null', 'null'), (3, '\"JSON null\"', '[null]')"
    )
    change = shop.propose(
        "update docs set j = 'null', k = '1' where id = 1",
        "update docs set j = null where id = 2",
        "update docs set j = 'null' where id = 3",
    )
    assert [(r["before"]["j"], r["after"]["j"]) for r in change["rows"]] == [
        (None, "JSON null"),
        ("JSON null", None),
        ('JSON "JSON null"', "JSON null"),
    ]
    assert [(r["before"]["k"], r["after"]["k"]) for r in change["rows"]] == [(None, "1"), ("null",) * 2, ("[null]",) * 2]
    assert shop.approve(change)["status"] == "applied"
    shop.do("create domain prefs as jsonb")
    shop.table("more", "id int primary key, p prefs, note text", "(1, null, 'null'), (2, 'null', null)")
    change = shop.propose(
        "update more set p = 'null', note = null where id = 1", "update more set p = null, note = 'null' where id = 2"
    )
    assert [(r["before"], r["after"]) for r in change["rows"]] == [
        ({"id": 1, "p": None, "note": "null"}, {"id": 1, "p": "JSON null", "note": None}),
        ({"id": 2, "p": "JSON null", "note": None}, {"id": 2, "p": None, "note": "null"}),
    ]


def test_a_json_column_is_shown_as_it_is_written(shop):
    """Unlike jsonb it may say the same key twice, and hold a character that PostgreSQL's texts can't."""
    shop.do("create domain settings as json")
    shop.table(
        "docs",
        "id int primary key, k json, s settings, n int",
        r"""(1, '{"role":  "user"}', '[1,  2]', 1), (2, '{"a": "\u0000"}', null, 2)""",
    )
    change = shop.propose(
        """update docs set k = '{"role": "admin", "role": "user"}', s = '[1, 2]' where id = 1""",
        "update docs set n = 3 where id = 2",
    )
    assert [(r["before"], r["after"]) for r in change["rows"]] == [
        (
            {"id": 1, "k": '{"role":  "user"}', "s": "[1,  2]", "n": 1},
            {"id": 1, "k": '{"role": "admin", "role": "user"}', "s": "[1, 2]", "n": 1},
        ),
        ({"id": 2, "k": r'{"a": "\u0000"}', "s": None, "n": 2}, {"id": 2, "k": r'{"a": "\u0000"}', "s": None, "n": 3}),
    ]
    assert shop.approve(change)["status"] == "applied"
    assert shop.one("select k::text from docs where id = 1") == '{"role": "admin", "role": "user"}'
    shop.table("more", "id int primary key, s settings", "(1, '{}')")
    assert shop.propose("update more set s = '{ }'")["rows"][0]["after"] == {"id": 1, "s": "{ }"}


def test_many_rows_take_no_longer_than_they_should(shop):
    """A thousand new rows, and as many that refer to them without a foreign key, so each has to be found by its number."""
    shop.table("letters", "id int generated always as identity primary key, who text, extra jsonb")
    shop.table("mail_log", "id int generated always as identity primary key, letter_id int, what text")
    shop.do("insert into signoff.rule (tbl, max_rows) values ('letters', 1000), ('mail_log', 1000)")
    began = time.monotonic()
    change = shop.propose("""with l as (insert into letters (who) select 'customer ' || g from generate_series(1, 1000) g returning id)
                             insert into mail_log (letter_id, what) select id, 'sent' from l""")
    assert shop.approve(change)["status"] == "applied"
    assert time.monotonic() - began < 15, "it takes about 2 seconds, and far longer if it looks at every pair of rows"


def test_a_column_that_is_worked_out_when_it_is_read(shop):
    if shop.own.info.server_version < 180000:
        pytest.skip("new in PostgreSQL 18")
    shop.table("boxes", "id int primary key, a int, b int, area int generated always as (a * b) virtual", "(1, 2, 3)")
    change = shop.propose("update boxes set a = 4")
    assert change["rows"][0]["after"] == {"id": 1, "a": 4, "b": 3}, "it has no value yet, and saying null would be wrong"
    assert shop.approve(change)["status"] == "applied"


def test_a_key_with_another_column_in_its_index(shop):
    shop.table("codes", "id int, name text, primary key (id) include (name)", "(1, 'a')")
    change = shop.propose("update codes set name = 'b'")
    assert [(r["key"], r["before"]["name"], r["after"]["name"]) for r in change["rows"]] == [({"id": 1}, "a", "b")]


def test_a_table_that_is_gone_by_now(shop):
    shop.table("gone", "id int primary key, note text", "(1, 'a')")
    shop.table("renamed", "id int generated always as identity primary key, note text")
    old, new, waiting = (
        shop.propose("delete from gone"),
        shop.propose("insert into renamed (note) values ('a')"),
        shop.propose("delete from gone"),
    )
    shop.approve(old)
    shop.do("drop table gone; alter table renamed rename to other")
    assert shop.s.shown(old["id"])["rows"][0]["before"] == {"id": 1, "note": "a"}
    assert shop.s.shown(new["id"])["rows"][0]["after"]["note"] == "a"
    assert shop.s.for_agent(new["id"])["rows"][0]["columns"] == {"id": "hidden from you", "note": "hidden from you"}
    done = shop.approve(waiting)
    assert (done["status"], done["note"]) == ("failed", 'relation "gone" does not exist')


def test_watching_a_table_again_or_one_of_its_partitions(shop):
    shop.do("select signoff.watch('orders'), signoff.watch('orders')")
    shop.do("create table days (day date) partition by range (day); create table day_1 partition of days default")
    shop.do("select signoff.watch('days'), signoff.watch('day_1'); grant insert on days to signoff_agent")
    change = shop.propose("insert into days values ('2027-01-01')")
    assert len(change["rows"]) == 1, "and not once for each time"
    assert shop.approve(change)["status"] == "applied"


def test_after_the_database_was_restarted(shop):
    """Connections from before are no use any more, and nobody should have to find that out."""
    shop.propose("update products set stock = 0")
    shop.do(
        "select pg_terminate_backend(pid) from pg_stat_activity where datname = current_database() and pid <> pg_backend_pid()"
    )
    for _ in range(4):
        assert shop.s.get(1)["status"] == "waiting"


def test_a_table_without_a_primary_key(shop):
    shop.do(
        "create table notes (txt text); insert into notes values ('a'), ('a'), ('b'); select signoff.watch('notes'); grant select, insert, update, delete on notes to signoff_agent"
    )
    change = shop.propose("update notes set txt = 'c' where txt = 'a'")
    assert sorted((r["before"], r["after"]) for r in change["rows"] if r["before"]) == [({"txt": "a"}, None)] * 2
    assert shop.approve(change)["status"] == "applied"
    assert sorted(shop.do("select txt from notes")) == [("b",), ("c",), ("c",)]


def test_partitions_and_views(shop):
    shop.do("""create table readings (day date, n int, primary key (day, n)) partition by range (day);
               create table readings_1 partition of readings for values from ('2026-01-01') to ('2026-07-01');
               create table readings_2 partition of readings for values from ('2026-07-01') to ('2027-01-01');
               insert into readings values ('2026-02-01', 1);
               create view paid as select * from orders where status = 'paid';
               select signoff.watch('readings'); grant select, insert, update, delete on readings, paid to signoff_agent""")
    change = shop.propose("update readings set day = '2026-08-01'")
    assert sorted((r["table"], r["before"] is None) for r in change["rows"]) == [
        ("public.readings_1", False),
        ("public.readings_2", True),
    ]
    assert shop.approve(change)["status"] == "applied"
    assert shop.approve(shop.propose("update paid set status = 'shipped' where id = 1"))["status"] == "applied"


@pytest.mark.parametrize(("text", "word"), [
    ("update x", "update"), ("  \n\tDELETE from", "delete"), ("-- update\ncommit", "commit"), ("/* a /* b */ update */ commit", "commit"),
    ("/* never closed update", ""), ("-- only a comment", ""), ("", ""), ("(select 1)", ""), ("/**/with/**/x", "with"), ("/*/ update */ drop", "drop"),
])  # fmt: skip
def test_first_word(text, word):
    assert first_word(text) == word
