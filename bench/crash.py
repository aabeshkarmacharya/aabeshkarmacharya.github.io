"""Kills PostgreSQL's own processes with -9, again and again, while approved changes are applied.

    ./dev.sh 18 && PG=18 ./run.sh python bench/crash.py

The whole server goes down each time and recovers, so use one that nobody else needs.  In the
end every change has to be there, once.  It takes about a minute.
"""

import contextlib
import logging
import random
import sys
import threading
import time
from pathlib import Path

import psycopg
from psycopg_pool import PoolTimeout

sys.path.insert(0, str(Path(__file__).parent.parent / "tests"))
from conftest import ROOT, Shop, make

CHANGES, SECONDS = 150, 45
GONE = (psycopg.OperationalError, PoolTimeout)  # what the service sees when the server goes down
ACCOUNTS = """
create table accounts (id int primary key, balance numeric(12, 2) not null);
insert into accounts select i, 1000 from generate_series(1, 150) i;
create table slow (s float); insert into slow values (0);
select signoff.watch('accounts'); grant select, insert, update on accounts to signoff_agent; grant select on slow to signoff_agent
"""


def killer(dsn: str, stop: threading.Event, kills: list[int]) -> None:
    while not stop.wait(0.3 + random.random() * 0.7):
        with contextlib.suppress(*GONE), psycopg.connect(dsn, autocommit=True) as db:
            found = db.execute(
                "select pid from pg_stat_activity where usename like 'signoff%' order by random() limit 1"
            ).fetchone()
            if found:
                kills.append(found[0])
                db.execute(f"copy (select 1) to program 'kill -9 {found[0]}'")


def worker(shop: Shop, until: float) -> None:
    """Applies what has been approved, as the service does when it starts, for as long as there is any."""
    while time.monotonic() < until:
        try:
            if not shop.s.resume():
                return
        except GONE:
            time.sleep(0.05)


def main() -> None:
    logging.getLogger("psycopg.pool").setLevel(logging.CRITICAL)  # it has a lot to say about lost connections
    make("crash", (ROOT / "src/pg_signoff/schema.sql").read_text("utf-8"), ACCOUNTS)
    shop = Shop("crash")
    changes = [
        shop.propose(
            f"update accounts set balance = balance + {i} where id = {i}",
            f"insert into accounts select {1000 + i}, {i} from slow where pg_sleep(s) is not null",
        )
        for i in range(1, CHANGES + 1)
    ]
    for change in changes:
        shop.approve_only(change)
    shop.do("update slow set s = 0.03")
    stop, kills = threading.Event(), list[int]()
    killing = threading.Thread(target=killer, args=(shop.owner_dsn, stop, kills))
    killing.start()
    workers = [threading.Thread(target=worker, args=(shop, time.monotonic() + SECONDS)) for _ in range(3)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    stop.set()
    killing.join()
    worker(shop, time.monotonic() + 60)  # the last few in peace
    shop.own.close()
    with psycopg.connect(shop.owner_dsn) as db:
        became = db.execute("select status, count(*)::int from signoff.change group by 1").fetchall()
        balances = dict(db.execute("select id, balance from accounts").fetchall())
        logged = db.execute("select count(*), count(distinct xid) from signoff.row_log").fetchone()
    shop.s.close()
    print(f"{CHANGES} approved changes, PostgreSQL killed {len(kills)} times.  They are now: {dict(became)}")
    assert became == [("applied", CHANGES)], "not all of them were applied"
    assert balances == {i: 1000 + i for i in range(1, CHANGES + 1)} | {1000 + i: i for i in range(1, CHANGES + 1)}, (
        "not once each"
    )
    assert logged == (2 * CHANGES, CHANGES), "two rows each"
    print("Each was applied once.")


if __name__ == "__main__":
    main()
