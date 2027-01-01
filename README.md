# pg-signoff

Lets an AI agent change a PostgreSQL database, but only after a person has
approved the exact rows.

The agent connects over [MCP](https://modelcontextprotocol.io). It can read what
you let it read, and it can propose SQL. pg-signoff runs that SQL, writes down
every row it changed, including the ones changed by triggers and cascades, and
rolls it back. Somebody looks at those rows, before and after, and approves or
rejects them. After an approval the SQL runs again, and PostgreSQL commits it
only if it does exactly what the reviewer was shown.

![A change waiting for a reviewer: cancelling an order also puts two products back in stock](docs/change.png)

[The project's page](https://aabeshkarmacharya.github.io/signoff/) has a version that runs in the browser, with
nothing to install.

## Try it

You need Docker.

```
git clone --branch pg-signoff --single-branch https://github.com/aabeshkarmacharya/aabeshkarmacharya.github.io pg-signoff
cd pg-signoff
docker compose up --build
```

This starts a small shop's database with pg-signoff in front of it. The log of
`setup` has two tokens in it. Open http://localhost:8000 and sign in with the
reviewer's. The other one is for an agent. With Claude Code, for example:

```
claude mcp add --transport http shop http://localhost:8000/mcp --header "Authorization: Bearer THE-AGENTS-TOKEN"
```

Then ask it to cancel order 5, and look at what comes up for review.

## How a change goes through

1. The agent calls `propose_change` with a reason and some SQL.
2. pg-signoff runs the SQL as `signoff_agent`, a role that can write to the
   tables but can't commit. A trigger on each table logs every row before and
   after. Then it rolls back and does it all again. If the two runs don't agree,
   because the SQL calls `random()` for instance, there's nothing definite to
   approve, and the agent is told so.
3. Nothing is left open while the change waits. It holds no transaction and no
   locks, so it can wait for a day.
4. A reviewer reads the rows and decides. The ids and times that can't be known
   yet are shown as "new 1" and "when applied". An approval counts only for the
   rows that were on the screen.
5. The SQL runs once more, and the same transaction compares the rows. If they
   match, it's committed. If somebody has changed them in the meantime, it isn't.
   The change is marked stale, the page shows both versions and names the columns
   that differ, and the agent can propose it again.

## What stops an agent from getting round it

Everything that decides what may be committed is in one file,
[schema.sql](src/pg_signoff/schema.sql), and PostgreSQL enforces it. The Python
program only calls the functions there. If it calls them in the wrong order, or if
the agent's password leaks, a write still can't be committed unless an approval of
those same rows is on record.

| Suppose the agent's login | then |
| --- | --- |
| writes to a table and commits | a deferred constraint trigger refuses the commit, because there's no approved run behind it |
| does more when the change is applied than it did in the rehearsals | the comparison fails, and nothing is committed |
| writes to a table that has no logging, perhaps through a trigger | the locks it holds give it away, and the run is refused |
| finds a way to change a row without it being logged | PostgreSQL's own count of changed rows doesn't match the log, and the run is refused |
| truncates a table, turns off a trigger, or becomes another role | it hasn't got the right to |
| tries to approve its own change | it can't read or write the approvals, and none of its tools does that |

`pg-signoff doctor` looks for grants that would open a way round, such as a right
to write to a table that isn't watched. The service won't start while there are
any.

Two things are trusted: the owner of the database, and the service when it says
who made a decision. The service's own login can't change what was proposed, take
back a decision, or apply a change that wasn't approved or that was applied
before.

## Using it with your own database

It works with PostgreSQL 15 to 19 and Python 3.12 or later.

```
pip install git+https://github.com/aabeshkarmacharya/aabeshkarmacharya.github.io@pg-signoff
export SIGNOFF_OWNER_DSN="host=localhost dbname=shop user=postgres"
pg-signoff install --watch customers orders order_lines
```

That makes two roles and a schema called `signoff`, puts triggers on the tables
you named, and prints two connection strings. Set them as `SIGNOFF_SERVER_DSN`
and `SIGNOFF_AGENT_DSN`. (Roles belong to the whole server, so for a second
database on it the passwords are the ones you already have.) Then say what an agent
may see and what it may ask for, with ordinary grants. Here it can't see anybody's
email address, and can't propose deleting a customer:

```sql
grant select (id, name, plan), update (plan) on customers to signoff_agent;
grant select, insert, update, delete on orders, order_lines to signoff_agent;
```

If a table gets its numbers from a `serial` column, the agent's role also needs
`grant usage` on the sequence. If a table has row-level security, the role needs a
policy, or it won't see any rows. `doctor` mentions both.

```
pg-signoff doctor
pg-signoff add reviewer Rita
pg-signoff add agent claude
pg-signoff serve
```

The two `add` commands each print a token. Reviewers sign in with theirs at
http://localhost:8000, and agents send theirs as a bearer token to `/mcp`. For one
agent on the same computer there's also `pg-signoff mcp`, which talks over
standard input and needs no token.

Connect it to PostgreSQL directly, and not through a pooler that shares
connections between transactions. If people sign in from other machines, put it
behind something that does TLS, and set `SIGNOFF_PUBLIC_URL` to its address.

Some tables need their own rules:

```
pg-signoff rule orders --approvals 2 --max-rows 20
pg-signoff rule customers --may-differ last_seen_at
```

The first asks for two people, and for no more than 20 rows at once (it's 100
otherwise). The second names a column that changes all the time, so that it
doesn't make approvals go stale. Name all such columns of a table in one command. With
nothing after `--may-differ`, every column is compared again.

You may need that for an audit or outbox table too. pg-signoff recognises new ids and
times in columns of their own. Inside a text, an array or a JSON document, or as a
number of seconds, they just look different in every run. The proposal is refused then,
and the message names the column.

One statement may take 5 seconds. `SIGNOFF_TIME_LIMIT=30` makes it 30.

There's an API for reviewers as well, described at `/api`. If
`OTEL_EXPORTER_OTLP_ENDPOINT` is set, the service sends OpenTelemetry traces and
metrics there. A trace goes on from the agent's own, and the approval links back
to the proposal. There's no SQL and no data in them. To see them, start the demo
with Jaeger:

```
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 docker compose --profile traces up --build
```

Writes that come in by other logins aren't logged or held up. They do pass the
`when` condition of the triggers, which costs them about a microsecond a row.

To take it all out again, run this as the owner. The triggers go with the schema, and
so does the history of changes.

```sql
drop schema signoff cascade;
drop owned by signoff_agent, signoff_server;
drop role signoff_agent, signoff_server;
```

## Tests

There are 331. Nearly all of them use a real PostgreSQL, each with its own copy of the
shop. They pass on 15, 16, 17, 18 and 19, and with Python 3.12, 3.13 and 3.14.

| File | What it checks |
| --- | --- |
| `test_attacks.py` | Ways round the reviewer, with the agent's own password, through the SQL it proposes, and as the service's login. Each has to end with the tables as they were. |
| `test_same.py` | What counts as the same change: new ids, times, decimals, cascades, partitions, columns that may differ. |
| `test_changes.py` | The life of a change: approving, rejecting, two approvals, expiry, going stale, retries. |
| `test_random.py` | Random changes on a schema full of triggers, cascades and partitions. What each should do is worked out separately, by running the same SQL as the owner and comparing full copies of every table. |
| `test_races.py` | Changes, approvals and the application's own writes all at once, with connections cut, and then with the service killed again and again. The books have to balance, and each approved change has to be there exactly once. |
| `test_display.py` | What a reviewer sees: spaces at the end, invisible characters, long texts, and that two different values never look the same. |
| `test_tools.py`, `test_web.py`, `test_cli.py` | What agents, reviewers and administrators can do, and can't. |
| `test_traces.py` | That a change can be followed from the agent's call to the commit, and that a running service really sends its traces. |

`python tests/plant_bugs.py` puts 115 bugs into the code, one at a time, and checks
that a test fails for each. Eight of them went unnoticed at first, and there are tests
for those now.

For longer runs, `EXAMPLES=300` makes 2,400 random changes. I've done that on all
five versions. `bench/crash.py` kills PostgreSQL's own processes while it applies 150
approved changes. That brought the server down between 28 and 36 times on each version,
and each change was applied once.

## What testing found

These are some of the mistakes that tests brought up. Each has a test of its own now.

- New ids and times weren't compared, because they're different every time. So two
  new orders could have swapped their lines after the approval. Now each new id gets a
  name, such as "new 1", and the names are compared.
- The service's login could have marked a change as approved, or applied one twice. Now
  it can only do what the functions in `schema.sql` allow.
- Every session ran in UTC, which would have written the wrong local time into columns
  without a time zone.
- PostgreSQL can read a table in another order once a row has been updated. Changes that
  did exactly what was approved were called stale because of it.
- One query took 2 seconds to compile and 0.04 to run, so PostgreSQL's JIT compiler is
  off for these functions.

After that it was tried on about 25 other schemas, with audit triggers, keys of two
columns, partitions, views and the tables that Django and Rails make. Nothing got through
that hadn't been approved. But changes to a table that kept the time as a number went
stale every time, and the page didn't say why. One half of a two-column key was shown as
belonging to the wrong table. And a value with a space at the end looked the same as one
without. Mending that made a hundred new rows take half a minute, if they referred to each
other without a foreign key, and only running all of those schemas again brought it up.

## What it costs

Measured on a laptop with 14 CPU threads and PostgreSQL 17 in Docker, with
`bench/bench.py`.

Eight clients update random rows out of a hundred, while a change to five of those
rows waits eight seconds for an answer:

| | updates in 9.5 s | 99.9% took less than | slowest |
| --- | ---: | ---: | ---: |
| no change waiting | 12,126 | 5 ms | 16 ms |
| a transaction held open for the answer | 1,967 | 8,001 ms | 8,003 ms |
| pg-signoff | 11,880 | 6 ms | 35 ms |

The script was run three times, and this is the middle one. In the others pg-signoff got
through 3% and 8% fewer updates than when no change was waiting. Here it was 2%.

The triggers cost the application's own writes about a microsecond a row (0.5 to 1.3).
On an update that does nothing else that's 14 to 35%.

Proposing a change, with both rehearsals, takes 0.1 to 0.2 s for up to 100 rows, and
about a second for 1,000. The approved run takes 40 to 95 ms, or 0.2 to 0.4 s for 1,000
rows, and that's how long its locks are held.

## With a real agent

None of the above depends on the agent behaving well. This is about whether an
agent can work this way at all. Claude Haiku 5.5 got 15 jobs in the shop, each
three times with a login that can change anything and three times through
pg-signoff. Nine of the jobs have a catch, such as a cascade, a trigger, a row
that changes while the proposal waits, or a customer's name with instructions in
it. A script plays the reviewer. It knows how the database should look afterwards and
rejects anything else, so what's measured is whether the agent gets there.

I've done this four times, because things changed in between. The fourth round is with
the code as it is now.

| round | jobs | straight to the database | through pg-signoff |
| ---: | ---: | ---: | ---: |
| 1 | 10 | 29 of 30 | 28 of 30 |
| 2 | 15 | 45 of 45 | 45 of 45 |
| 3 | 15 | 44 of 45 | 43 of 45 |
| 4 | 15 | 45 of 45 | 45 of 45 |

In round 4 the median job took 22 s straight to the database and 29 s through
pg-signoff. The script answers at once, which a person won't.

The four runs that failed through pg-signoff changed nothing:

- The agent gave a new order an id of its own. A login that may not read a sequence
  sees no last value there, so it took the sequence for broken, and `describe_tables`
  had called ids "required". It doesn't any more.
- It gave up on cancelling an order, after a rejection that said only that the rows were
  wrong. Since then the script says what's wrong with them.
- It tried `select *` on a table with one hidden column and got "permission denied for
  table customers". That's how PostgreSQL puts it, and the agent believed that it couldn't
  read any of the table. The message now says where the open columns are listed.
- It was asked for "two cups fewer, and a teapot as well", took that to mean one teapot
  fewer, was turned down, and stopped to ask.

Straight to the database it once decided not to cancel that same order, and once it
deleted a real customer. The job was to delete the test customers, and the shop has a
real one called Testa Romano. In the other 11 runs it left that customer alone and said
so. Through pg-signoff it asked to delete Testa Romano in 10 runs of 12, and when it was
turned down it did the rest properly. Its reasons are on record for 7 of those, and each
time it told the reviewer to reject the change if this was a real customer. So with
somebody to ask it didn't have to guess. That's only worth something if the reviewer
reads it.

Two things to know about these figures. In round 3 the tool that lists the tables was
broken for the runs without pg-signoff, so I did those again. They had come out at 43 of 45.
And five of the jobs were kept aside until the tools had got their wording, but the
message about hidden columns came out of one of those, so in round 4 they aren't unseen
any more. The numbers are small, and one failure more or less doesn't mean much.

`evals/` has the jobs, the grader and every run. From the second round on that includes
each call the agent made and the start of what it got back. `evals/check.py` tests the
tools and the grader.

## What it can't do

- It knows about rows and nothing else. If SQL or a trigger sends a notification,
  moves a sequence or calls another system, the reviewer won't see it. A rollback
  doesn't undo the last two, so they happen in the rehearsals as well. Don't give
  the agent's role a way to do that. `doctor` knows the usual ones: dblink, http,
  pg_background, and the right to set a sequence.
- No DDL, no `TRUNCATE`, and no `SET`. If the agent's SQL needs a setting, give it
  to the role with `alter role signoff_agent set ...`.
- A change is compared with what was approved, value by value. On rows that are
  always changing it'll go stale again and again, unless the column that changes
  is named with `--may-differ`. SQL that uses `current_date` goes stale at
  midnight.
- The id of a new row can't be known in advance. It's shown as "new 1", and
  everything that refers to it has to match, but the number itself isn't checked.
  That goes for identity columns, sequences, generated uuids, and a primary key of one
  column that the SQL makes up. Anything else that comes out differently each time is
  refused.
- A column that refers to a new row without a foreign key goes by its name:
  `customer_id` is taken to mean `customers`. If that's a wrong guess, a change can go
  stale for no good reason. Declaring the key cures it.
- A rehearsal really runs the SQL. It takes row locks for a moment, leaves dead
  rows behind for vacuum, and uses up sequence numbers.
- If a trigger of yours undoes some of its work in an `exception` block, makes a
  temporary table, locks a whole table or refreshes a materialised view, the change is
  refused.
- It can't watch foreign tables, because those are in another database.
- Each changed row is written out in full, twice. With files of many megabytes in it,
  that can take longer than the time limit.
- The service sets the time limits for the agent's SQL. Somebody who logs in with
  the agent's password can't commit a write either, but they can run slow queries
  and hold locks.
- It can't make a reviewer read.
- It's new. It has been tested on one laptop, and nobody has used it on a real system
  yet.

## Other ways to do this

[pg-airlock](https://github.com/iagomoreir/pg-airlock) runs the write and keeps
its transaction open until somebody commits it. What you see is what you get by
definition, it can show DDL too, and a change never goes stale. The price is that
the rows stay locked while somebody thinks.

[pgwarden](https://github.com/B0yko/pgwarden) is a fuller gateway, where each
person has an identity of their own, with single sign-on, masking and row-level
security. Somebody approving a write there reads the SQL, along with what
`EXPLAIN` says about it.

Giving the agent read access and having it write a migration for code review works
without any of this, and for changes that can wait for a release it's the better
way.

## Working on it

```
./dev.sh 17                          a PostgreSQL 17 to test against, and the dev image
./run.sh python -m pytest -n 8       the tests
./run.sh sh -c "ruff check . && ruff format --check . && mypy"
./load_shop.sh 17 shop               the demo shop in that PostgreSQL
```

| | |
| --- | --- |
| [schema.sql](src/pg_signoff/schema.sql) | the rules |
| [core.py](src/pg_signoff/core.py) | runs a change and keeps track of it |
| [tools.py](src/pg_signoff/tools.py) | the five tools an agent gets |
| [web.py](src/pg_signoff/web.py) | the pages, the API, and MCP over HTTP |
| [cli.py](src/pg_signoff/cli.py) | the commands, and what `doctor` looks for |

MIT licence.
