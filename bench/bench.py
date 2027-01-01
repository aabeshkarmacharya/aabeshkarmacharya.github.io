"""Measures three things, in about two minutes:  ./run.sh python bench/bench.py

1. What the application notices while a person is thinking, next to the obvious alternative:
   run the change, leave its transaction open, and commit when they say yes.
2. What the triggers cost everybody else's writes.
3. How long a change holds its locks, by how many rows it changes.
"""

import os
import random
import statistics
import sys
import threading
import time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).parent.parent / "tests"))
from conftest import ROOT, Shop, make

THINKING = float(os.environ.get("THINKING", "8"))
ACCOUNTS = """
create table accounts (id int primary key, balance numeric(12, 2) not null, note text);
insert into accounts select i, 1000, repeat('x', 60) from generate_series(1, 1000) i;
select signoff.watch('accounts'); grant select, insert, update, delete on accounts to signoff_agent;
insert into signoff.rule (tbl, max_rows, may_differ) values ('accounts', 2000, '{balance}');  -- the clients change it all the time
"""


def setup() -> Shop:
    make("bench", (ROOT / "src/pg_signoff/schema.sql").read_text("utf-8"), ACCOUNTS)
    return Shop("bench")


def application(shop: Shop, seconds: float, meanwhile) -> list[float]:
    """Eight clients, each adding to one of a hundred busy accounts at a time.  Returns how long each update took, in ms."""
    took: list[float] = []
    until = time.perf_counter() + seconds

    def client(seed: int) -> None:
        rng = random.Random(seed)
        with psycopg.connect(shop.owner_dsn, autocommit=True) as db:
            while time.perf_counter() < until:
                began = time.perf_counter()
                db.execute("update accounts set balance = balance + 1 where id = %s", [rng.randint(1, 100)])
                took.append((time.perf_counter() - began) * 1000)
                time.sleep(0.005)

    clients = [threading.Thread(target=client, args=(i,)) for i in range(8)]
    for c in clients:
        c.start()
    time.sleep(0.5)
    meanwhile()
    for c in clients:
        c.join()
    return took


def waiting(shop: Shop) -> None:
    sql = "update accounts set note = '{}' where id between 40 and 44"  # the same five busy rows for both

    def nobody() -> None:
        pass

    def held() -> None:
        with shop.agent() as session:
            shop.do("alter table accounts disable trigger user")  # only the waiting is being measured here
            session.execute(sql.format("held"))
            time.sleep(THINKING)
            session.commit()
        shop.do("alter table accounts enable trigger user")

    def signoff() -> None:
        change = shop.propose(sql.format("approved"))
        time.sleep(THINKING)
        assert shop.approve(change)["status"] == "applied"

    cases = {"nobody is changing anything": nobody, "transaction held open": held, "pg-signoff": signoff}
    took: dict[str, list[list[float]]] = {name: [] for name in cases}
    application(shop, 3, nobody)  # the first seconds are slower than the rest
    for _ in range(3):
        for name, what in cases.items():
            took[name].append(sorted(application(shop, THINKING + 1.5, what)))

    print(f"1. Eight clients updating 100 accounts while a person takes {THINKING:.0f} s over a change to 5 rows (median of 3)")
    print(f"   {'':<32}{'updates':>9}{'median':>10}{'99.9%':>10}{'slowest':>11}")
    for name, rounds in took.items():
        updates, middle, most, slowest = (
            statistics.median(of(r) for r in rounds)
            for of in (len, statistics.median, lambda r: r[int(len(r) * 0.999)], lambda r: r[-1])
        )
        print(f"   {name:<32}{updates:>9,}{middle:>7.1f} ms{most:>7.1f} ms{slowest:>8.1f} ms")


def overhead(shop: Shop) -> None:
    shop.do(
        "create table plain (id int primary key, n int not null); create table watched (id int primary key, n int not null); select signoff.watch('watched')"
    )
    rows = 200_000
    ms: dict[str, list[float]] = {"plain": [], "watched": []}
    for _ in range(7):
        for table in ms:
            shop.do(f"truncate {table}")
            shop.do(f"insert into {table} select i, 0 from generate_series(1, {rows}) i")
            shop.do(f"vacuum analyze {table}")
            began = time.perf_counter()
            shop.do(f"update {table} set n = n + 1")
            ms[table].append((time.perf_counter() - began) * 1000)
    plain, watched = statistics.median(ms["plain"]), statistics.median(ms["watched"])
    print(f"\n2. The application's own writes: {rows:,} rows updated in {plain:.0f} ms, and {watched:.0f} ms with the triggers")
    print(f"   {(watched - plain) / rows * 1000:+.2f} microseconds a row ({(watched / plain - 1) * 100:+.0f}%)")


def by_size(shop: Shop) -> None:
    print("\n3. How long a change takes, by how many rows it changes (median of 9)")
    print(f"   {'rows':>7}{'propose':>12}{'one run':>12}")
    for n in (1, 10, 100, 1000):
        whole, runs = [], []
        real = shop.s._run

        def timed(statements, change=None, real=real, runs=runs):
            began = time.perf_counter()
            try:
                return real(statements, change)
            finally:
                runs.append((time.perf_counter() - began) * 1000)

        shop.s._run = timed
        for _ in range(9):
            began = time.perf_counter()
            change = shop.propose(f"update accounts set balance = balance + 1 where id <= {n}")
            whole.append((time.perf_counter() - began) * 1000)
            shop.s.withdraw(change["id"], "tester")
        shop.s._run = real
        print(f"   {n:>7,}{statistics.median(whole):>9.0f} ms{statistics.median(runs):>9.0f} ms")


if __name__ == "__main__":
    bench = setup()
    print(bench.one("select split_part(version(), ' on ', 1)"), f"on {os.cpu_count()} CPUs\n")
    for part in (waiting, overhead, by_size):
        if part.__name__ in (sys.argv[1:] or ["waiting", "overhead", "by_size"]):
            part(bench)
    bench.close()
