"""Every test gets its own copy of the shop, in a real PostgreSQL."""

import contextlib
import os
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql

from pg_signoff.core import Limits, Signoff

ROOT = Path(__file__).parent.parent
HOST = os.environ.get("PGHOST_TEST", f"signoff-pg{os.environ.get('PG', '17')}")
OWNER = f"host={HOST} user=postgres password=dev"
TABLES = ["customers", "products", "orders", "order_lines", "refunds"]


class Shop:
    """One database: the service, the owner's connection, and a way to log in as the agent."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.server_dsn = f"host={HOST} dbname={name} user=signoff_server password=s"
        self.agent_dsn = f"host={HOST} dbname={name} user=signoff_agent password=a"
        self.owner_dsn = f"{OWNER} dbname={name}"
        self.own = psycopg.connect(self.owner_dsn, autocommit=True)
        self.s = Signoff(self.server_dsn, self.agent_dsn, Limits(statement_ms=2000, lock_ms=600), pool_size=12)
        self.s.open()

    def close(self) -> None:
        self.s.close()
        self.own.close()

    def do(self, query: str, *params: Any) -> list[tuple[Any, ...]]:
        """Run something as the owner, the way the shop's own software would."""
        found = self.own.execute(query, params or None)  # type: ignore[call-overload]
        return found.fetchall() if found.description else []

    def agent(self, **how: Any) -> psycopg.Connection[Any]:
        """Log in the way somebody who had got hold of the agent's password would."""
        return psycopg.connect(self.agent_dsn, **how)

    def snapshot(self, tables: list[str] | None = None) -> Counter[tuple[str, str]]:
        """Every row there is, as a multiset."""
        every = " union all ".join(f"select '{t}', to_jsonb(x)::text from {t} x" for t in tables or TABLES)
        return Counter(tuple(r) for r in self.do(every))  # type: ignore[misc]

    def propose(self, *statements: str, reason: str = "a test") -> dict[str, Any]:
        return self.s.propose("tester", reason, statements)

    def approve(self, change: dict[str, Any], by: str = "Rita") -> dict[str, Any]:
        return self.s.decide(change["id"], by, True, change["print"])

    def approve_only(self, change: dict[str, Any], by: str = "Rita") -> None:
        """Leave a change approved and not applied, as if the service had been killed in between."""
        self.s.ask("select signoff.decide(%s, %s, true, %s)", [change["id"], by, change["print"]])

    def one(self, query: str, *params: Any) -> Any:
        return self.do(query, *params)[0][0]

    def table(self, name: str, columns: str, rows: str = "") -> None:
        """Add a watched table that the agent may use."""
        self.do(
            f"create table {name} ({columns}); select signoff.watch('{name}'); grant select, insert, update, delete on {name} to signoff_agent"
        )
        if rows:
            self.do(f"insert into {name} values {rows}")

    def later(self) -> None:
        """Turn the switch that a statement with a time bomb in it looks at."""
        self.do("update switch set is_on = true")


def make(name: str, *scripts: str) -> None:
    """Create a database from some SQL files."""
    with psycopg.connect(OWNER, autocommit=True) as db:
        for role, password in (("signoff_server", "s"), ("signoff_agent", "a")):
            with contextlib.suppress(psycopg.errors.DuplicateObject, psycopg.errors.UniqueViolation):
                db.execute(sql.SQL("create role {} login password {}").format(sql.Identifier(role), sql.Literal(password)))
        db.execute(f"drop database if exists {name} with (force)")
        db.execute(f"create database {name}")
    with psycopg.connect(f"{OWNER} dbname={name}", autocommit=True) as db:
        for script in scripts:
            db.execute(script.encode())


@pytest.fixture(scope="session")
def mine(worker_id: str) -> str:
    """Sets this process's databases apart from those of other test runs on the same server."""
    return os.environ.get("NAMES", "") + worker_id


@pytest.fixture(scope="session")
def template(mine: str) -> str:
    name = f"template_{mine}"
    make(name, *((ROOT / p).read_text("utf-8") for p in ("demo/shop.sql", "src/pg_signoff/schema.sql", "demo/grants.sql")))
    return name


@pytest.fixture
def shop(template: str, mine: str) -> Iterator[Shop]:
    name = f"shop_{mine}"
    with psycopg.connect(OWNER, autocommit=True) as db:
        db.execute(f"drop database if exists {name} with (force)")
        db.execute(f"create database {name} template {template}")
    it = Shop(name)
    yield it
    it.close()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
