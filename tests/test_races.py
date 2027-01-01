"""Everybody at once, with connections cut and the service killed in between.

The accounts have to add up in the end: what they started with, plus what the application added,
plus what each applied change did, once.
"""

import contextlib
import multiprocessing
import os
import random
import signal
import threading
import time
from collections import Counter
from decimal import Decimal

import psycopg
import pytest

from pg_signoff.core import Limits, Refused, Signoff, WrongState

SECONDS = float(os.environ.get("RACE_SECONDS", "4"))


@pytest.fixture
def bank(shop):
    shop.table("accounts", "id int primary key, balance numeric(12, 2) not null")
    shop.do(
        "insert into accounts select i, 1000 from generate_series(1, 200) i; create table app_ledger (account int, amount numeric(12, 2))"
    )
    return shop


def together(enough, *jobs):
    """Run each job over and over in its own thread until enough has happened, and raise the first thing that went wrong."""
    stop, wrong = threading.Event(), []

    def again(job, seed):
        rng = random.Random(seed)
        while not stop.is_set():
            try:
                job(rng)
            except Exception as error:
                wrong.append(error)
                stop.set()

    threads = [threading.Thread(target=again, args=(job, i)) for i, job in enumerate(jobs)]
    for t in threads:
        t.start()
    began = time.monotonic()
    while not stop.wait(0.2) and time.monotonic() - began < 60 and not (time.monotonic() - began > SECONDS and enough()):
        pass
    stop.set()
    for t in threads:
        t.join(30)
        assert not t.is_alive(), "stuck"
    if wrong:
        raise wrong[0]


def check_the_books(shop):
    """Each account against the application's ledger and the applied changes, and the log against both."""
    expected = {i: Decimal(1000) for (i,) in shop.do("select id from accounts")}
    for account, amount in shop.do("select account, sum(amount) from app_ledger group by 1"):
        expected[account] += amount
    done = shop.s.ask("select * from signoff.change where status = 'applied'")
    for change in done:
        for r in change["rows"]:
            expected[r["key"]["id"]] += Decimal(r["after"]["balance"]) - Decimal(r["before"]["balance"])
    assert dict(shop.do("select id, balance from accounts")) == expected
    assert len({c["xid"] for c in done}) == len(done)
    assert {x for (x,) in shop.do("select distinct xid from signoff.row_log")} == {c["xid"] for c in done}
    assert shop.one("select count(*) from signoff.row_log") == sum(len(c["rows"]) for c in done)
    return Counter(
        dict(
            shop.s.ask("select status, count(*)::int as n from signoff.change group by 1")
            and shop.do("select status, count(*)::int from signoff.change group by 1")
        )
    )


@pytest.mark.parametrize("cut", [False, True], ids=["calm", "connections cut"])
def test_the_books_balance(bank, cut):
    dead = (psycopg.OperationalError, psycopg.errors.AdminShutdown)
    here = threading.local()

    def app(rng):
        """The shop's own software: two accounts in one transaction, always in the same order."""
        if not hasattr(here, "db") or here.db.closed:
            here.db = psycopg.connect(bank.owner_dsn)
        one, two = sorted(rng.sample(range(1, 201), 2))
        amount = rng.randint(-50, 50)
        with contextlib.suppress(psycopg.errors.DeadlockDetected), here.db.transaction():
            for account, by in ((one, amount), (two, -amount)):
                here.db.execute("update accounts set balance = balance + %s where id = %s", [by, account])
                here.db.execute("insert into app_ledger values (%s, %s)", [account, by])
        time.sleep(rng.random() * 0.1)

    def agent(rng):
        low = rng.randint(1, 199)
        with contextlib.suppress(Refused, *(dead if cut else ())):
            bank.propose(f"update accounts set balance = balance + {rng.randint(1, 9)}.25 where id between {low} and {low + 1}")

    def reviewer(name):
        def decide(rng):
            with contextlib.suppress(WrongState, *(dead if cut else ())):
                for change in bank.s.changes(waiting=True):
                    if change["status"] == "waiting":
                        bank.s.decide(change["id"], name, rng.random() < 0.9, change["print"])
            time.sleep(0.01)

        return decide

    def resume(_):
        with contextlib.suppress(WrongState, *(dead if cut else ())):
            bank.s.resume()
        time.sleep(0.02)

    def cutter(rng):
        role = rng.choice(["signoff_agent", "signoff_agent", "signoff_server"])
        with psycopg.connect(bank.owner_dsn, autocommit=True) as db:
            db.execute(
                "select pg_terminate_backend(pid) from pg_stat_activity where datname = current_database() and usename = %s order by random() limit 1",
                [role],
            )
        time.sleep(
            0.03 if rng.random() < 0.95 else 1
        )  # and now and then it lets them be, or a slow machine would get nothing done

    def enough():
        n = dict(bank.do("select status, count(*) from signoff.change group by 1"))
        return n.get("applied", 0) >= 20 and n.get("stale", 0) + n.get("rejected", 0) >= 3

    everybody = [app, app, agent, agent, agent, reviewer("Rita"), reviewer("Sam"), resume, resume]
    together(enough, *everybody, *([cutter] if cut else []))
    for _ in range(50):
        if not bank.s.ask("select 1 from signoff.change where status = 'approved'"):
            break
        with contextlib.suppress(*dead):
            bank.s.resume()
    seen = check_the_books(bank)
    print(dict(seen))
    assert not seen["approved"]
    assert seen["applied"] >= 10, seen  # on a machine that is so busy that it ran out of time before there were 20


def test_ten_people_press_approve_at_once(bank):
    for n in range(8):
        change = bank.propose(f"update accounts set balance = balance + 1 where id = {n + 1}")
        ready, seen = threading.Barrier(10), []

        def press(i, change=change, ready=ready, seen=seen):
            ready.wait()
            try:
                seen.append(bank.s.decide(change["id"], f"person {i}", True, change["print"])["status"])
            except WrongState as error:
                seen.append(str(error))

        people = [threading.Thread(target=press, args=(i,)) for i in range(10)]
        for p in people:
            p.start()
        for p in people:
            p.join(30)
        assert len(seen) == 10
        bank.s.resume()
        assert bank.one("select balance from accounts where id = %s", n + 1) == 1001
        assert bank.one("select count(*) from signoff.decision where change = %s", change["id"]) == 1, "the rest were too late"
    assert check_the_books(bank) == {"applied": 8}


def _serve(server_dsn, agent_dsn, ready):
    """Another copy of the service, which applies whatever has been approved until it is killed."""
    signoff = Signoff(server_dsn, agent_dsn, Limits())
    signoff.open()
    ready.set()
    while True:
        signoff.resume()


def test_killing_the_service_again_and_again(bank):
    """Kill -9 at a random moment until all the work is done.  Every approved change is still applied, and only once.

    The service gets a little longer each time it has finished nothing, and less when it has, so about half of
    the kills come before it's done, on a slow computer as well as on a fast one."""
    bank.do("create table slow (s float); insert into slow values (0); grant select on slow to signoff_agent")
    changes = []
    for i in range(24):
        n = i + 1
        changes.append(
            bank.propose(
                f"update accounts set balance = balance where id = {n}",
                f"insert into accounts select {1000 + i}, 0 from slow where pg_sleep(s) is not null",
            )
        )
    for change in changes:
        bank.approve_only(change)
    bank.do("update slow set s = 0.01")
    here, rng, longest, left, kills = multiprocessing.get_context("forkserver"), random.Random(1), 0.1, 24, 0
    here.set_forkserver_preload(["test_races"])
    while left and kills < 500:
        ready = here.Event()
        copy = here.Process(target=_serve, args=(bank.server_dsn, bank.agent_dsn, ready))
        copy.start()
        assert ready.wait(20)
        time.sleep(0.02 + rng.random() * longest)
        os.kill(copy.pid, signal.SIGKILL)
        copy.join()
        kills += 1
        before, left = left, bank.one("select count(*) from signoff.change where status = 'approved'")
        longest *= 1.25 if left == before else 0.8
    assert bank.do("select status, count(*) from signoff.change group by 1") == [("applied", 24)]
    assert bank.one("select count(*) from accounts where id >= 1000") == 24
    assert bank.do("select count(*), count(distinct xid) from signoff.row_log") == [(48, 24)], "two rows each"
    print(f"{kills} kills")
    assert kills >= 5, "it was done before it could be killed"
