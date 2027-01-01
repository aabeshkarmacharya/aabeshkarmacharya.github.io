"""Puts one bug at a time into pg-signoff and checks that the tests notice.

    PG=17 python tests/plant_bugs.py          all of them, a few at a time
    PG=17 python tests/plant_bugs.py guard    only the ones with "guard" in their name
    PG="15 16 17" python tests/plant_bugs.py  spread over several servers

Each bug is a small edit that leaves the code running but wrong.  A bug that no test notices
means a test is missing.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).parent.parent
SQL, CORE, WEB, TOOLS, CLI, LOOK = (
    f"src/pg_signoff/{f}" for f in ("schema.sql", "core.py", "web.py", "tools.py", "cli.py", "display.py")
)
# The random and race tests are left out: these bugs should be caught by a test that says what is wrong.
TESTS = ["display", "changes", "same", "attacks", "tools", "web", "cli", "traces"]
LIKELY = {
    "late": "same",
    "web": "web",
    "display": "display",
    "tools": "tools",
    "query": "tools",
    "doctor": "cli",
    "install": "cli",
    "guard": "attacks",
    "start": "attacks",
    "service": "attacks",
    "capture": "attacks",
    "session": "attacks",
    "who": "attacks",
    "traces": "traces",
}

BUGS = [
    ("start: a change can be applied twice", SQL, "if c.xid is not null then", "if false then"),
    ("start: takes the status's word for it", SQL, "d.approve and d.print = c.print) < c.needs then", "d.approve and d.print = c.print) < 0 then"),
    ("start: approvals of other rows count", SQL, "d.approve and d.print = c.print) < c.needs then", "d.approve) < c.needs then"),
    ("start: rejections count too", SQL, "d.approve and d.print = c.print) < c.needs then", "d.print = c.print) < c.needs then"),
    ("service: may rewrite a change", SQL, "grant select, update (status, note, settled_at, now_does) on signoff.change", "grant select, insert, update on signoff.change"),
    ("service: may open a run half way", SQL, "grant select, insert (change, token_hash), delete on signoff.run", "grant select, insert, delete on signoff.run"),
    ("guard: lets an unfinished run commit", SQL, "if now_in is distinct from 'closing' then", "if now_in is distinct from 'closing' and now_in is distinct from 'open' then"),
    ("guard: lets rows in after the check", SQL, "if now_in is distinct from 'closing' then", "if now_in is distinct from 'closing' and now_in is distinct from 'applied' then"),
    ("guard: only looks when there is a run", SQL, "if now_in is distinct from 'closing' then", "if now_in <> 'closing' then"),
    ("finish: a rehearsal can be committed", SQL, "    insert into signoff.row_log (xid, tbl, op) values (r.xid, 0, 'void');\n", ""),
    ("finish: applies whatever it did", SQL, "if signoff.print_of(does) = c.print then", "if true then"),
    ("finish: compares only how many rows", SQL, "if signoff.print_of(does) = c.print then", "if jsonb_array_length(did) = jsonb_array_length(c.rows) then"),
    ("finish: doesn't look for unseen writes", SQL, "if wrong is not null then raise exception '%', wrong using errcode = 'SO002'; end if;\n    did", "did"),
    ("finish: doesn't wait for deferred triggers", CORE, '                session.execute("set constraints all immediate")\n', ""),
    ("unseen: ignores tables nobody watches", SQL, "filter (where mode = 'RowExclusiveLock' and not exists", "filter (where false and not exists"),
    ("unseen: ignores stronger locks", SQL, "filter (where mode <> all (weak))", "filter (where false)"),
    ("unseen: doesn't count the rows", SQL, "where coalesce(counted.n, '[0, 0, 0]') <> coalesce(logged.n, '[0, 0, 0]')", "where false"),
    ("start: runs a change nobody approved", SQL, "if c.status <> 'approved' then raise exception 'change % is %'", "if c.status = 'applied' then raise exception 'change % is %'"),
    ("start: an approval lasts for ever", SQL, "if c.expires_at < now() then raise", "if false then raise"),
    ("token: any will do", SQL, "where id = run_id and token_hash = sha256(convert_to(token, 'UTF8'));", "where id = run_id;"),
    ("capture: shows rounded numbers", SQL, "set extra_float_digits = 3 ", ""),
    ("capture: shows dates the agent's way", SQL, " set datestyle = 'ISO, YMD'", ""),
    ("capture: forgets what was removed", SQL, "case when tg_op <> 'INSERT' then signoff.as_json", "case when tg_op = 'UPDATE' then signoff.as_json"),
    ("capture: goes by current_user", SQL, "for each row when (session_user = ''signoff_agent'') execute function signoff.capture()", "for each row when (current_user = ''signoff_agent'') execute function signoff.capture()"),
    ("watch: truncate is allowed", SQL, "raise exception 'an agent may not truncate %', tg_relid::regclass using errcode = 'SO003';", "return null;"),
    ("capture: a JSON null looks like none", SQL, "if not empty then j :=", "if false then j :="),
    ("capture: shows less than json says", SQL, "format(case when 'json'::regtype in (t.oid, typbasetype) then", "format(case when false then"),
    ("capture: forgets about domains", SQL, "case when atttypid < 16384 then atttypid else (select typbasetype from pg_type t where t.oid = atttypid) end as kind", "atttypid as kind"),
    ("capture: a text can pass for a JSON null", SQL, " or j ->> col like 'JSON %' then", " then"),
    ("capture: virtual columns look empty, 18+", SQL, "coalesce(bool_or(kind = 'json'::regtype or virtual), false)", "coalesce(bool_or(kind = 'json'::regtype), false)"),
    ("watch: a second time is an error", SQL, "create or replace trigger signoff_capture", "create trigger signoff_capture"),
    ("watch: a partition on its own is an error", SQL, "and tgparentid <> 0) then return; end if;", "and false) then return; end if;"),
    ("watch: foreign tables", SQL, "where oid = tbl) = 'f' then", "where oid = tbl) = 'x' then"),
    ("brake: never stops", SQL, "if n % 1000 = 0 and", "if false and"),
    ("late: times aren't compared", SQL, "case when m = 0 then ''", "case when true then ''"),
    ("late: any new row will do", SQL, "'new ' || k || i.name", "'new row' || i.name"),
    ("late: any value may be late", SQL, "from cell where kind in ('open', 'time')", "from cell where kind in ('open', 'time') union all select n, col, kind, 'may differ', null from cell where kind = 'reference'"),
    ("late: a key always belongs to its own row", SQL, "c.kind = 'reference' and h.tbl = c.tbl, h.made desc", "h.n <> c.n, h.made desc"),
    ("late: an id goes by any key it is in", SQL, "h.made desc, h.is_key desc, h.root, h.col) as best", "h.root, h.col) as best"),
    ("late: doesn't say which half of a key", SQL, "case when not h.is_key then ' (' || h.col || ')' end", "null"),
    ("late: part of a key passes for a new id", SQL, " and (h.made or h.is_key)", ""),
    ("late: whatever has a default passes for a new id", SQL, "filled ~ '\\(' and exists (select from pg_index where", "filled ~ '\\(' or exists (select from pg_index where"),
    ("late: any uuid with a default passes for a new id", SQL, "(gen_random_uuid|uuid_generate_v\\w+|uuidv[47])", "(\\w+)"),
    ("late: numbered in the order they were added", SQL, "order by holds[n] collate \"C\", mark[n], n) as k", "order by n) as k"),
    ("late: ignores what a row refers to", SQL, "i.col || ' > ' || mark[i.whose]", "i.col"),
    ("late: ignores what refers to a row", SQL, "i.col || ' < ' || mark[i.n]", "i.col"),
    ("late: says nothing of the time zone", SQL, "case when zone !~* ", "case when false and zone !~* "),
    ("late: table names don't help", SQL, "case when strpos(lower(l.col), stem) > 0 then length(stem) else 0 end desc, ", ""),
    ("late: a reference may be to its own table", SQL, "c.kind = 'reference' and h.tbl = c.tbl, h.made desc", "h.made desc"),
    ("late: the table that fits once will do", SQL, "having count(distinct (l.nth, l.n)) = l.of", "having true"),
    ("late: half a key says it all", SQL, "depth + 1, cardinality(k.conkey) = 1", "depth + 1, true"),
    ("late: a table that is gone is an error", SQL, "signoff.name_of(signoff.root_of(to_regclass(r.tbl))) as root", "signoff.name_of(signoff.root_of(r.tbl::regclass)) as root"),
    ("late: given ids look generated", SQL, " and not l.same @> v", ""),
    ("net: what else is in the index is in the key", SQL, "any ((i.indkey::int2[])[0:i.indnkeyatts - 1])", "any (i.indkey)"),
    ("net: changes that cancel out are listed", SQL, "group by tbl, key, row, row::text having sum(n) <> 0", "group by tbl, key, row, row::text, id, n having sum(n) <> 0"),
    ("net: 24.5 and 24.50 are the same", SQL, "group by tbl, key, row, row::text having", "group by tbl, key, row having"),
    ("propose: blames a column that may differ", SQL, "'$[*] ? (@.kind <> \"open\")'", "'$[*]'"),
    ("finish: doesn't say what is different", SQL, "'unlike', signoff.unlike(signoff.canonical(c.rows, c.late, c.ran_at), does)", "'unlike', null"),
    ("propose: one rehearsal", CORE, "_, second = self._run(statements)", "second = first"),
    ("propose: no limit on rows", SQL, "where t.n > (signoff.rule_for(t.tbl)).max_rows order", "where false order"),
    ("propose: a rule stops at the partitions", SQL, "where r.tbl in (t, signoff.root_of(t))", "where r.tbl = t"),
    ("propose: the first table's rule counts", SQL, "(select max((signoff.rule_for((r ->> 'table')::regclass)).approvals) from", "(select min((signoff.rule_for((r ->> 'table')::regclass)).approvals) from"),
    ("decide: one approval is always enough", SQL, "and d.approve) >= c.needs)", "and d.approve) >= 1)"),
    ("decide: doesn't check what was on the screen", SQL, "if seen is distinct from c.print then", "if false then"),
    ("decide: settled changes can be decided again", SQL, "if c.status <> 'waiting' then raise", "if c.status = 'applied' then raise"),
    ("decide: never expires", SQL, "if c.status = 'waiting' and c.expires_at < now() then", "if false then"),
    ("agent: sees hidden columns", SQL, "has_column_privilege('signoff_agent', attrelid, attnum, 'select')) may", "true) may"),
    ("agent: a table that is gone is an error", SQL, "signoff.root_of(to_regclass(r ->> 'table')) and attnum > 0", "signoff.root_of((r ->> 'table')::regclass) and attnum > 0"),
    ("agent: may use decide", SQL, "grant execute on function signoff.start, signoff.closing, signoff.finish to signoff_agent;", "grant execute on all functions in schema signoff to signoff_agent; grant select, insert, update on all tables in schema signoff to signoff_agent;"),
    ("session: connections are never checked", CORE, "check=ConnectionPool.check_connection,", ""),
    ("session: limits can be lifted", CORE, '                    session.execute("reset all")  # or it could lift the time limits for the next one\n', ""),
    ("session: several statements in one", CORE, "session.execute(sql.encode(), prepare=True)", "session.execute(sql.encode(), prepare=False)"),
    ("session: anything can be proposed", CORE, "if first_word(sql) not in WRITES:", "if False:"),
    ("session: comments fool it", CORE, "depth, i = depth + step", "depth, i = 0 if step < 0 else 1"),
    ("session: times out and tries for ever", CORE, " and not isinstance(error, psycopg.errors.QueryCanceled)", ""),
    ("session: a second may look the same twice", CORE, "if _may_hold_the_time(first):", "if False:"),
    ("apply: gives up when a row is locked", CORE, "if _passing(error):\n                    span", "if False:\n                    span"),
    ("apply: a stale change is left approved", CORE, 'if verdict == "stale":', 'if verdict == "never":'),
    ("query: values the client can't read", CORE, "cursor.adapters.register_loader(oid, TextLoader)", "pass"),
    ("query: unknown tables are left out", CORE, "if missing := set(names) - ", "if missing := set() and set(names) - "),
    ("query: may write", CORE, "                session.read_only = True\n", ""),
    ("query: reads everything first", CORE, "for row in cursor.stream(sql.strip().rstrip(\";\").encode()):", "for row in cursor.execute(sql.strip().rstrip(\";\").encode()).fetchall():"),
    ("who: an agent's token signs a reviewer in", CORE, "where kind = %s and active and token_hash", "where kind <> %s || 'x' and active and token_hash"),
    ("who: removed people still get in", CORE, "where kind = %s and active and", "where kind = %s and"),
    ("withdraw: any agent's change", CORE, "where id = %s and agent = %s and status = 'waiting'\"", "where id = %s and agent <> %s || 'x' and status = 'waiting'\""),
    ("web: no sign-in needed to decide", WEB, "        if not reviewer:\n            return RedirectResponse(\"/login\", 303)\n        try:", "        reviewer = reviewer or \"nobody\"\n        try:"),
    ("web: other sites can send forms", WEB, "and urlsplit(origin).netloc != request.headers.get(\"host\")", "and False"),
    ("web: browsers can't sign in", WEB, '"Referrer-Policy": "same-origin"', '"Referrer-Policy": "no-referrer"'),
    ("web: MCP without a token", WEB, "if name is None:", "if False:"),
    ("web: a reviewer's token works for MCP", WEB, 'self.signoff.who, "agent", token', 'self.signoff.who, "reviewer", token'),
    ("tools: agents see each other's changes", TOOLS, "signoff.get, change, agent())", "signoff.get, change)"),
    ("tools: hundreds of tables in full", TOOLS, "len(found) <= 30", "True"),
    ("display: hidden characters stay hidden", LOOK, "if unicodedata.category(ch) in HIDDEN and", "if False and"),
    ("display: marks can be imitated", LOOK, "'<span class=\"sign\">[{}]</span>'", "'[{}]'"),
    ("display: spaces at the end are left out", LOOK, "boxed(text_of(value), ends)", "boxed(text_of(value).strip(), plain_sight)"),
    ("display: two values can look the same", LOOK, "if looks(old) == looks(new):", "if False:"),
    ("display: 24.5 and '24.5' are the same", LOOK, "differs = written(old) != written(new)", "differs = old != new"),
    ("display: cuts and doesn't say so", LOOK, ".format(sight(text[:MOST])) + small(length)", ".format(sight(text[:MOST]))"),
    ("display: shows too little of what changes", LOOK, "end -= len(", "end += len("),
    ("display: strikes out what isn't touched", LOOK, 'if did == "changed" and differs else ""', 'if did == "changed" else ""'),
    ("install: says it is done when it isn't", CLI, 'done.append("Installed the signoff schema")', 'print("Installed the signoff schema")'),
    ("install: mistakes give a traceback", CLI, "    except psycopg.Error as error:\n        sys.exit(why(error))", "    finally:\n        pass"),
    ("install: does nothing as a module", CLI, '\n\nif __name__ == "__main__":\n    main()\n', "\n"),
    ("doctor: misses what is behind a view", CLI, "where w.ev_class = rel and", "where false and"),
    ("doctor: misses tables that inherit", CLI, "where inhparent = rel", "where false"),
    ("doctor: misses functions with other rights", CLI, "where p.prosecdef and", "where false and"),
    ("doctor: misses the roles it is in", CLI, "pg_has_role('signoff_agent', r.oid, 'member')", "false"),
    ("doctor: misses roles it has to switch to", CLI, "pg_has_role('signoff_agent', r.oid, 'member')", "pg_has_role('signoff_agent', r.oid, 'usage')"),
    ("doctor: objects to functions that only read", CLI, "p.provolatile = 'v' and ", ""),
    ("doctor: objects to views that can't be written", CLI, "pg_relation_is_updatable(c.oid, true) & 28 <> 0", "true"),
    ("doctor: misses tables nobody watches", CLI, "and t.tgenabled in ('O', 'A'))\"\"\",", ")\"\"\","),
    ("traces: none are sent", CLI, "    trace.set_tracer_provider(traces)\n", ""),
    ("traces: the last ones are lost", CLI, "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n", ""),
    ("traces: an approval doesn't point back", CORE, "\"signoff.apply\", links=links, ", "\"signoff.apply\", "),
    ("doctor: misses trigger rights", CLI, "('TRUNCATE', 'TRIGGER', 'REFERENCES', 'MAINTAIN')", "('TRUNCATE', 'REFERENCES', 'MAINTAIN')"),
]  # fmt: skip


SERVERS = os.environ.get("PG", "17").split()


def try_one(n: int, bug: tuple[str, str, str, str]) -> tuple[str, bool, str]:
    name, path, old, new = bug
    servers = [s for s in SERVERS if "18+" not in name or int(s) >= 18]
    if not servers:
        return name, True, "not tried, as it needs PostgreSQL 18"
    first = LIKELY.get(name.split(":")[0], "changes")
    tests = [f"tests/test_{t}.py" for t in sorted(TESTS, key=lambda t: t != first)]
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "app"
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns(".*", "__pycache__", "page", "node_modules"))
        target = copy / path
        text = target.read_text("utf-8")
        if text.count(old) != 1:
            return name, False, f"the edit matches {text.count(old)} times"
        target.write_text(text.replace(old, new), "utf-8")
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-x", "-q", "--no-header", "--tb=line", "-p", "no:cacheprovider", *tests],
            cwd=copy,
            env=os.environ | {"PYTHONPATH": str(copy / "src"), "NAMES": f"bug{n}", "PG": servers[n % len(servers)]},
            capture_output=True,
            text=True,
        )
        failed = [line for line in run.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))]
        return (
            name,
            run.returncode == 1 and bool(failed),
            failed[0].split(" - ")[0].removeprefix("FAILED ") if failed else run.stdout[-300:] + run.stderr[-300:],
        )


if __name__ == "__main__":
    chosen = [b for b in BUGS if all(w in b[0] for w in sys.argv[1:])]
    missed, began = [], time.monotonic()
    with ThreadPoolExecutor(int(os.environ.get("JOBS", "12"))) as pool:
        for job in as_completed([pool.submit(try_one, n, bug) for n, bug in enumerate(chosen)]):
            name, caught, how = job.result()
            missed += [] if caught else [name]
            print(f"{time.monotonic() - began:4.0f}s {'caught' if caught else 'MISSED'}  {name:<48} {how}", flush=True)
    print(f"{len(chosen) - len(missed)} of {len(chosen)} planted bugs caught")
    sys.exit(bool(missed))
