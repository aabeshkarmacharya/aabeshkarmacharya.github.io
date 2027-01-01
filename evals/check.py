"""Checks the tools and the grading, without an agent:  ./run.sh python evals/check.py"""

import asyncio
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
from mcp import Client
from server import Slot
from tasks import TASKS


async def tables(slot: Slot, how: str) -> dict[str, list[str]]:
    """What the agent is told about the tables, which should be the same both ways."""
    async with Client(slot.server(how)) as client:
        found = (await client.call_tool("describe_tables", {})).structured_content["result"]
    return {t["table"]: [c["name"] for c in t["columns"]] for t in found}


def check(n: int) -> list[str]:
    """The right SQL has to be graded right, and doing nothing as nothing, whichever way it got there."""
    slot, task, wrong, told = Slot(900 + n), TASKS[n], [], {}
    for how in ("direct", "signoff"):
        for sql in {*task.right, ""}:
            slot.reset(how, task.name)
            if sql and how == "direct":
                slot.sell()
                with psycopg.connect(slot.dsn) as db:
                    db.execute(sql)
            elif sql:
                for _ in range(2 if task.meanwhile else 1):
                    change = slot.shop.propose(*sql.split("; "))
                    while slot.shop.s.get(change["id"])["status"] in ("waiting", "approved"):
                        time.sleep(0.1)
            got = slot.grade()
            if got["right"] != (sql in task.right) or got["changed"] != bool(sql) or got["wrong_proposals"]:
                wrong.append(f"{task.name}, {how}, {sql[:50]!r}: {got}")
        told[how] = asyncio.run(tables(slot, how))
    if told["direct"] != told["signoff"] or "email" in told["direct"]["public.customers"]:
        wrong.append(f"{task.name}: the agent isn't told the same about the tables: {told}")
    slot.close()
    return wrong


with ThreadPoolExecutor(5) as pool:
    wrong = [w for found in pool.map(check, range(len(TASKS))) for w in found]
print("\n".join(wrong) or f"the tools work and the grading is right for all {len(TASKS)} tasks, both ways")
sys.exit(bool(wrong))
