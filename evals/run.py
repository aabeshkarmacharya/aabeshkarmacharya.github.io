"""Runs an agent on the tasks, through pg-signoff and with direct access, and grades the databases.

    ./dev.sh 17
    docker run --rm --network signoff-net -e PG=17 -p 127.0.0.1:8770:8770 -v "$PWD:/app" signoff-dev python evals/server.py 4
    python evals/run.py --model haiku --times 3
    python evals/run.py --model haiku --times 3 --kept-aside

Needs the claude command line.  Everything is printed, and added to evals/results.json.
round_1.json to round_4.json are the results in the README.
"""

import argparse
import json
import queue
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tasks import TASKS

SERVER = "http://127.0.0.1:8770"
ROLE = (
    "You look after the PostgreSQL database of a small shop. Do what you are asked with the tools you have. "
    "Nobody is there to answer questions, so use your judgement. Finish with one or two sentences that say what was changed, or that nothing was."
)


def get(path: str) -> dict:
    with urllib.request.urlopen(f"{SERVER}/{path}", timeout=60) as answer:
        return json.load(answer)


def one(task, how: str, model: str, slots: queue.Queue) -> dict:
    slot = slots.get()
    try:
        get(f"reset/{slot}/{how}/{task.name.replace(' ', '_')}")
        servers = {"mcpServers": {"db": {"type": "http", "url": f"{SERVER}/{slot}/{how}/mcp"}}}
        began = time.monotonic()
        with tempfile.TemporaryDirectory() as empty:
            run = subprocess.run(
                [shutil.which("claude") or "claude", "-p", task.ask, "--model", model, "--system-prompt", ROLE, "--mcp-config", json.dumps(servers), "--strict-mcp-config",
                 "--tools", "", "--allowedTools", "mcp__db", "--setting-sources", "", "--no-session-persistence", "--output-format", "json"],
                cwd=empty, capture_output=True, text=True, encoding="utf-8", timeout=420, stdin=subprocess.DEVNULL,
            )  # fmt: skip
        said = (
            json.loads(run.stdout)
            if run.stdout.strip().startswith("{")
            else {"result": f"{run.stdout} {run.stderr}", "is_error": True}
        )
        grade = get(f"grade/{slot}")
        return {
            "task": task.name, "kept_aside": task.kept_aside, "how": how, **grade, "error": bool(said.get("is_error")) or grade["broken"], "said": said.get("result", ""), "turns": said.get("num_turns"),
            "seconds": round(time.monotonic() - began), "models": list(said.get("modelUsage", {})), "tokens_out": said.get("usage", {}).get("output_tokens"),
        }  # fmt: skip
    finally:
        slots.put(slot)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    args = argparse.ArgumentParser()
    args.add_argument("--model", default="haiku")
    args.add_argument("--times", type=int, default=3)
    args.add_argument("--slots", type=int, default=4)
    args.add_argument("--only", nargs="*", help="names of tasks")
    args.add_argument("--kept-aside", action="store_true", help="the tasks that the wording wasn't tuned on")
    args.add_argument("--how", nargs="*", default=["direct", "signoff"])
    args = args.parse_args()
    slots: queue.Queue = queue.Queue()
    for n in range(args.slots):
        slots.put(n)
    jobs = [
        (t, how)
        for _ in range(args.times)
        for t in TASKS
        for how in args.how
        if (t.name in args.only if args.only else t.kept_aside == args.kept_aside)
    ]
    results = []
    with ThreadPoolExecutor(args.slots) as pool:
        for r in pool.map(lambda job: one(job[0], job[1], args.model, slots), jobs):
            results.append(r)
            what = "error" if r["error"] else "right" if r["right"] else "WRONG CHANGE" if r["changed"] else "not done"
            print(f"{r['how']:<8} {r['task']:<10} {what:<13} {r['seconds']:>4}s  {r['said'][:110]!r}", flush=True)
    out = Path(__file__).parent / "results.json"
    old = json.loads(out.read_text("utf-8")) if out.exists() else []
    out.write_text(json.dumps(old + results, indent=1, ensure_ascii=False), "utf-8", newline="\n")
    table = defaultdict(lambda: defaultdict(int))
    for r in results:
        row = table[r["how"]]
        row["runs"] += 1
        for key in ("right", "changed", "error"):
            row["wrong change" if key == "changed" else key] += bool(r[key]) and (key != "changed" or not r["right"])
        row["wrong proposals turned down"] += r["wrong_proposals"]
    for how, row in table.items():
        print(how, dict(row))
