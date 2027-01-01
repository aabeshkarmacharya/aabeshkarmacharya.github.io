-- pg-signoff.  Every rule about what may be committed is in this file, so the rules
-- hold whichever program is driving.  That program is believed about one thing only,
-- which is who made a decision.
--
-- Three roles:
--   the owner       whoever runs this file
--   signoff_server  the service.  Passes on what agents propose and reviewers decide.
--                   It can't alter a change, take back a decision, or apply a change
--                   that hasn't been approved or that has been applied before
--   signoff_agent   runs the SQL an agent wrote.  It can write to a watched table,
--                   but it can't commit unless the change was approved
--
-- A change is run twice before anyone sees it, and each of those rehearsals is
-- rolled back.  Once approved it is run again, and it is committed only if it does
-- to the same rows what the reviewer was shown.

create schema signoff;
revoke all on schema signoff from public;
grant usage on schema signoff to signoff_server, signoff_agent;

create table signoff.change (
    id          bigint generated always as identity primary key,
    agent       text not null,
    reason      text not null,
    statements  text[] not null,
    status      text not null default 'waiting'
                check (status in ('waiting', 'approved', 'applied', 'rejected', 'stale', 'withdrawn', 'expired', 'failed')),
    needs       int not null check (needs > 0),         -- how many people have to approve
    rows        jsonb not null,                         -- what the last run did, row by row
    late        jsonb not null,                         -- columns that differed between the rehearsals
    print       text not null,                          -- fingerprint of what the reviewer is shown
    ran_at      timestamptz not null,                   -- when that run began
    note        text,                                   -- why it was rejected, went stale or failed
    now_does    jsonb,                                  -- a stale change: what it did when it was run again
    traceparent text,
    created_at  timestamptz not null default now(),
    expires_at  timestamptz not null,
    settled_at  timestamptz,
    xid         xid8                                    -- the transaction that applied it
);
create index on signoff.change (status, id);

create table signoff.decision (
    change     bigint not null references signoff.change,
    reviewer   text not null,
    approve    boolean not null,
    comment    text not null default '',
    print      text not null,                           -- what was on the reviewer's screen
    at         timestamptz not null default now(),
    primary key (change, reviewer, approve)             -- who has approved can still reject
);

create table signoff.person (                           -- reviewers, and agents that connect over HTTP
    name       text not null,
    kind       text not null check (kind in ('reviewer', 'agent')),
    token_hash bytea not null unique,
    active     boolean not null default true,
    primary key (kind, name)
);

create table signoff.rule (                             -- tables that differ from the defaults
    tbl        regclass primary key,
    approvals  int not null default 1 check (approvals > 0),
    max_rows   int not null default 100 check (max_rows > 0),
    may_differ text[] not null default '{}'             -- columns that aren't compared, such as a last_seen_at
);

-- One run of a change's SQL.  The agent's session shows the token to start and
-- finish a run.  The SQL in between never gets to see it.
create table signoff.run (
    id         bigint generated always as identity primary key,
    change     bigint references signoff.change,        -- empty for a rehearsal
    token_hash bytea not null,
    state      text not null default 'new' check (state in ('new', 'open', 'closing', 'applied', 'void')),
    xid        xid8,
    before     jsonb,                                   -- the statistics counters when it started
    at         timestamptz not null default now()
);
create unique index on signoff.run (xid);

-- Every row the agent's role has changed.  A rehearsal's entries are rolled back
-- with it, so what stays here is exactly what was committed: this is the audit log.
create table signoff.row_log (
    id         bigint generated always as identity primary key,
    xid        xid8 not null,
    tbl        regclass not null,
    op         text not null,
    old        jsonb,
    new        jsonb,
    at         timestamptz not null default now()
);
create index on signoff.row_log (xid);


-- Recording --------------------------------------------------------------------

create function signoff.name_of(tbl oid) returns text language sql stable set quote_all_identifiers = off as $$
    select format('%I.%I', n.nspname, c.relname) from pg_class c join pg_namespace n on n.oid = c.relnamespace where c.oid = tbl
$$;

create function signoff.root_of(tbl regclass) returns regclass language sql stable as $$
    select coalesce(pg_partition_root(tbl), tbl)
$$;

-- A partition goes by the rule of the table it is part of, unless it has its own.
create function signoff.rule_for(t regclass) returns signoff.rule language sql stable as $$
    select coalesce((select r from signoff.rule r where r.tbl in (t, signoff.root_of(t)) order by r.tbl = t desc limit 1),
                    (t, 1, 100, '{}')::signoff.rule)
$$;

-- A row as JSON, which has to show all there is to it.  A virtual column has no value until
-- somebody reads it, so it's left out.  A json column may say the same key twice, which jsonb
-- would hide, so it's the text it holds (but not inside an array).  And to_jsonb turns a JSON
-- null into the same thing as an SQL one.  It reads 'JSON null' here, and a text in a jsonb
-- column that starts like that is written out as JSON as well, so that it can't pass for one.
-- "docs" are the jsonb columns, and "odd" is whether there are any virtual or json ones.
create function signoff.as_json(tbl oid, r record, docs text[], odd boolean) returns jsonb
language plpgsql stable set search_path = pg_catalog, pg_temp as $$
declare
    j jsonb;
    col text;
    empty boolean;
begin
    if odd then
        execute (select format('select to_jsonb(x) from (select %s) x',
                               string_agg(format(case when 'json'::regtype in (t.oid, typbasetype) then '($1).%1$I::text as %1$I' else '($1).%1$I' end, attname), ', '))
                   from pg_attribute join pg_type t on t.oid = atttypid
                  where attrelid = tbl and attnum > 0 and not attisdropped and attgenerated <> 'v') into j using r;
    else
        j := to_jsonb(r);
    end if;
    foreach col in array docs loop
        if j -> col = 'null' and r::text ~ '[(,]null[,)]' or j ->> col like 'JSON %' then
            execute format('select ($1).%I is null', col) into empty using r;
            if not empty then j := j || jsonb_build_object(col, 'JSON ' || (j -> col)::text); end if;
        end if;
    end loop;
    return j;
end $$;

-- The settings are pinned because the agent's SQL could change them: with
-- extra_float_digits at -15 a reviewer would be shown 1e+06 for 1,499,999.  The last one
-- is for speed.  Without it PostgreSQL makes a new plan for the first query on every row.
create function signoff.capture() returns trigger
language plpgsql security definer
set search_path = pg_catalog, pg_temp set timezone = 'UTC' set datestyle = 'ISO, YMD' set intervalstyle = 'postgres'
set extra_float_digits = 3 set bytea_output = 'hex' set lc_monetary from current set plan_cache_mode = force_generic_plan as $$
declare
    docs text[];
    odd boolean;
begin
    select coalesce(array_agg(attname::text) filter (where kind = 'jsonb'::regtype and not virtual), '{}'),
           coalesce(bool_or(kind = 'json'::regtype or virtual), false) into docs, odd
      from (select attname, attgenerated = 'v' as virtual,       -- a type with a high number may be a domain
                   case when atttypid < 16384 then atttypid else (select typbasetype from pg_type t where t.oid = atttypid) end as kind
              from pg_attribute where attrelid = tg_relid and attnum > 0 and not attisdropped) a
     where virtual or kind in ('json'::regtype, 'jsonb'::regtype);
    insert into signoff.row_log (xid, tbl, op, old, new)
    values (pg_current_xact_id(), tg_relid, tg_op,
            case when tg_op <> 'INSERT' then signoff.as_json(tg_relid, old, docs, odd) end,
            case when tg_op <> 'DELETE' then signoff.as_json(tg_relid, new, docs, odd) end);
    return null;
end $$;

-- Stops an UPDATE without a WHERE at the thousandth row.  It has to run before each row
-- is changed: an after trigger would only run once the whole table was locked.  This
-- just keeps the application from waiting.  The limit itself is checked in propose.
create function signoff.brake() returns trigger
language plpgsql security definer set search_path = pg_catalog, pg_temp as $$
declare
    counter text := 'signoff.n' || tg_relid;
    n int := coalesce(nullif(current_setting(counter, true), ''), '0')::int + 1;
begin
    perform set_config(counter, n::text, true);
    if n % 1000 = 0 and n >= 10 * (signoff.rule_for(tg_relid)).max_rows then
        raise exception 'it changes at least % rows in %, and the most allowed at once is %',
              n, signoff.name_of(tg_relid), (signoff.rule_for(tg_relid)).max_rows using errcode = 'SO002';
    end if;
    return case when tg_op = 'DELETE' then old else new end;
end $$;

create function signoff.no_truncate() returns trigger language plpgsql as $$
begin
    raise exception 'an agent may not truncate %', tg_relid::regclass using errcode = 'SO003';
end $$;

-- Session_user, unlike a setting or current_user, is fixed when the session logs in.
create function signoff.watch(tbl regclass) returns void language plpgsql as $$
begin
    if (select relkind from pg_class where oid = tbl) = 'f' then
        raise exception '% is in another database, so what happens to it can''t be checked', tbl;
    end if;
    -- a partition has them from the table that it's part of
    if exists (select from pg_trigger where tgrelid = tbl and tgname = 'signoff_capture' and tgparentid <> 0) then return; end if;
    execute format('create or replace trigger signoff_capture after insert or update or delete on %s
                    for each row when (session_user = ''signoff_agent'') execute function signoff.capture()', tbl);
    execute format('create or replace trigger signoff_brake before insert or update or delete on %s
                    for each row when (session_user = ''signoff_agent'') execute function signoff.brake()', tbl);
    execute format('create or replace trigger signoff_no_truncate before truncate on %s
                    for each statement when (session_user = ''signoff_agent'') execute function signoff.no_truncate()', tbl);
end $$;

-- Fires at commit, once for each row the agent changed.  Without a finished,
-- approved run behind it the commit fails.
create function signoff.guard() returns trigger
language plpgsql security definer set search_path = pg_catalog, pg_temp as $$
declare
    now_in text := (select state from signoff.run where xid = pg_current_xact_id());
begin
    if now_in is distinct from 'closing' then
        raise exception '%', case now_in when 'void' then 'a rehearsal can''t be committed'
                                         when 'applied' then 'more rows were changed after the change was checked'
                                         else 'nothing this role writes is committed without an approved change' end
              using errcode = 'SO003';
    end if;
    return null;
end $$;
create constraint trigger guard after insert on signoff.row_log
    deferrable initially deferred for each row execute function signoff.guard();


-- Reading back what a transaction did ---------------------------------------------

create function signoff.key_columns(tbl oid) returns text[] language sql stable as $$
    select array_agg(a.attname::text order by a.attnum)
      from pg_index i join pg_attribute a on a.attrelid = i.indrelid and a.attnum = any ((i.indkey::int2[])[0:i.indnkeyatts - 1])
     where i.indrelid = tbl and i.indisprimary
$$;

-- A table afterwards is the table before, less every old row, plus every new one.
-- What doesn't cancel out is the change, whatever order it happened in.
create function signoff.net_rows(x xid8) returns jsonb language sql stable as $$
    with side as (
        select id, tbl, old as row, -1 as n from signoff.row_log where xid = x and old is not null
        union all
        select id, tbl, new, 1 from signoff.row_log where xid = x and new is not null
    ), keyed as (
        select s.*, (select jsonb_object_agg(k, s.row -> k) from unnest(t.cols) k) as key
          from side s join (select tbl, signoff.key_columns(tbl) as cols from side group by tbl) t using (tbl)
    ), image as (      -- seen is when the row was first touched, which for a new one is when it was added
        select tbl, key, row, sum(n) as n, min(seen) as seen from (select *, min(id) over (partition by tbl, key) as seen from keyed) k
         group by tbl, key, row, row::text having sum(n) <> 0
    ), paired as (
        select signoff.name_of(coalesce(g.tbl, c.tbl)) as tbl, coalesce(g.key, c.key) as key, g.row as before, c.row as after,
               greatest(abs(g.n), abs(c.n)) as times, c.seen
          from (select * from image where n < 0) g full join (select * from image where n > 0) c on g.tbl = c.tbl and g.key = c.key
    )
    select coalesce(jsonb_agg(jsonb_build_object('table', tbl, 'key', key, 'before', before, 'after', after)
                              order by tbl, before is null, case when before is not null then key end, seen, before::text, after::text), '[]')
      from paired, generate_series(1, times)
$$;

-- Three independent signs that something was changed and not recorded.  Returns
-- what is wrong, or null.
create function signoff.counts() returns jsonb language sql stable set search_path = pg_catalog, pg_temp as $$
    select coalesce(jsonb_object_agg(relid, jsonb_build_array(n_tup_ins, n_tup_upd, n_tup_del)), '{}')
      from pg_stat_xact_all_tables where n_tup_ins + n_tup_upd + n_tup_del > 0 and schemaname not in ('signoff', 'pg_toast')
$$;

create function signoff.unseen(x xid8, before jsonb) returns text
language plpgsql stable set search_path = pg_catalog, pg_temp as $$
declare
    bad text;
    weak constant text[] := '{AccessShareLock,RowShareLock,RowExclusiveLock}';
begin
    with held as (
        select k.oid, l.mode
          from pg_locks l join pg_class k on k.oid = l.relation and l.database = (select oid from pg_database where datname = current_database())
         where l.locktype = 'relation' and l.pid = pg_backend_pid() and l.granted
           and k.relkind in ('r', 'p', 'm', 'f') and k.relnamespace <> 'signoff'::regnamespace
    )
    select coalesce('it does more than add, change or remove rows in ' || string_agg(distinct signoff.name_of(oid), ', ') filter (where mode <> all (weak)),
                    'it also writes to ' || string_agg(distinct signoff.name_of(oid), ', ') filter (where mode = 'RowExclusiveLock' and not exists
                        (select from pg_trigger t where t.tgrelid = held.oid and t.tgfoid = 'signoff.capture()'::regprocedure and t.tgenabled in ('O', 'A')))
                    || ', which nobody is watching') into bad from held;
    if bad is not null then return bad; end if;

    if current_setting('track_counts') <> 'on' then return 'track_counts is off, so its rows can''t be counted'; end if;
    with counted as (
        select c.key::oid as tbl, jsonb_build_array((c.value ->> 0)::bigint - coalesce((before -> c.key ->> 0)::bigint, 0),
                                                    (c.value ->> 1)::bigint - coalesce((before -> c.key ->> 1)::bigint, 0),
                                                    (c.value ->> 2)::bigint - coalesce((before -> c.key ->> 2)::bigint, 0)) as n
          from jsonb_each(signoff.counts()) c
    ), logged as (
        select tbl::oid, jsonb_build_array(count(*) filter (where op = 'INSERT'), count(*) filter (where op = 'UPDATE'), count(*) filter (where op = 'DELETE')) as n
          from signoff.row_log where xid = x group by tbl
    )
    select string_agg(signoff.name_of(tbl), ', ') into bad from counted full join logged using (tbl)
     where coalesce(counted.n, '[0, 0, 0]') <> coalesce(logged.n, '[0, 0, 0]');
    return 'PostgreSQL counted rows that were not recorded, in ' || bad;
end $$;


-- A run, from the agent's session -------------------------------------------------

create function signoff.the_run(run_id bigint, token text) returns signoff.run
language plpgsql stable set search_path = pg_catalog, pg_temp as $$
declare r signoff.run;
begin
    select * into r from signoff.run where id = run_id and token_hash = sha256(convert_to(token, 'UTF8'));
    if r.id is null then raise exception 'no such run' using errcode = 'SO003'; end if;
    return r;
end $$;

create function signoff.start(run_id bigint, token text) returns void
language plpgsql security definer set search_path = pg_catalog, pg_temp as $$
declare
    r signoff.run := signoff.the_run(run_id, token);
    c signoff.change;
begin
    if r.state <> 'new' then raise exception 'this run has already started' using errcode = 'SO003'; end if;
    if r.change is not null then
        select * into c from signoff.change where id = r.change for update;             -- a second attempt waits here
        if c.status <> 'approved' then raise exception 'change % is %', c.id, c.status using errcode = 'SO004'; end if;
        if c.expires_at < now() then raise exception 'change % has expired', c.id using errcode = 'SO004'; end if;
        if c.xid is not null then raise exception 'change % has been applied before', c.id using errcode = 'SO004'; end if;
        if (select count(*) from signoff.decision d where d.change = c.id and d.approve and d.print = c.print) < c.needs then
            raise exception 'change % says it is approved, but not enough people approved its rows', c.id using errcode = 'SO004';
        end if;
    end if;
    update signoff.run set state = 'open', xid = pg_current_xact_id(),
           before = signoff.counts()
     where id = r.id;
end $$;

-- Between closing and finish the session says "set constraints all immediate", so
-- whatever the schema puts off until commit happens now and is seen with the rest.
create function signoff.closing(run_id bigint, token text) returns void
language plpgsql security definer set search_path = pg_catalog, pg_temp as $$
declare r signoff.run := signoff.the_run(run_id, token);
begin
    if r.state <> 'open' or r.xid <> pg_current_xact_id() then raise exception 'this run isn''t open here' using errcode = 'SO003'; end if;
    update signoff.run set state = 'closing' where id = r.id;
end $$;

-- Says what the transaction did, and whether it may be committed.  Only an approved
-- change that did what was approved may.  After anything else one more entry goes
-- in the log for the guard to trip over, so the transaction can't be committed even
-- by a program that forgets to roll it back.
--
-- This and the functions below go without the JIT compiler.  PostgreSQL can't guess how
-- many rows are in a JSON list, and would spend two seconds on compiling a query that
-- takes a few milliseconds.
create function signoff.finish(run_id bigint, token text) returns jsonb
language plpgsql security definer set search_path = pg_catalog, pg_temp set jit = off as $$
declare
    r signoff.run := signoff.the_run(run_id, token);
    c signoff.change;
    did jsonb;
    does jsonb;      -- the same, as it is compared
    wrong text;
begin
    if r.state <> 'closing' or r.xid <> pg_current_xact_id() then raise exception 'this run isn''t closing here' using errcode = 'SO003'; end if;
    set constraints all immediate;
    wrong := signoff.unseen(r.xid, r.before);
    if wrong is not null then raise exception '%', wrong using errcode = 'SO002'; end if;
    did := signoff.net_rows(r.xid);
    if r.change is not null then
        select * into c from signoff.change where id = r.change;
        does := signoff.canonical(did, c.late, now());
        if signoff.print_of(does) = c.print then
            update signoff.run set state = 'applied' where id = r.id;
            update signoff.change set status = 'applied', rows = did, ran_at = now(), settled_at = now(), xid = r.xid where id = c.id;
            return jsonb_build_object('verdict', 'applied', 'at', now(), 'rows', did);
        end if;
    end if;
    update signoff.run set state = 'void' where id = r.id;
    set constraints signoff.guard deferred;
    insert into signoff.row_log (xid, tbl, op) values (r.xid, 0, 'void');
    return jsonb_build_object('verdict', case when r.change is null then 'rehearsed' else 'stale' end, 'at', now(),
                              'zone', current_setting('timezone'), 'rows', did,
                              'unlike', signoff.unlike(signoff.canonical(c.rows, c.late, c.ran_at), does));
end $$;


-- Values that differ from one run to the next -------------------------------------

-- Whether a column makes up new ids by itself.  A new id isn't compared, so nothing
-- that could be an amount, or the id of something that exists, may pass for one.  A
-- default that calls some other function only counts where no two rows have the same.
create function signoff.makes_ids(tbl regclass, col text) returns boolean language sql stable set search_path = pg_catalog, pg_temp as $$
    select coalesce(bool_or(a.attidentity <> '' or a.attgenerated <> '' or filled ~ 'nextval\('
                            or filled ~ '^\(?(\w+\.)?(gen_random_uuid|uuid_generate_v\w+|uuidv[47])\('
                            or filled ~ '\(' and exists (select from pg_index where indrelid = a.attrelid and indisunique and indpred is null
                                                                                and indnkeyatts = 1 and indkey[0] = a.attnum)), false)
      from pg_attribute a left join pg_attrdef d on d.adrelid = a.attrelid and d.adnum = a.attnum,
           lateral (select pg_get_expr(d.adbin, d.adrelid) as filled) f
     where a.attname = col and a.attrelid in (tbl, signoff.root_of(tbl))          -- before PostgreSQL 17 only the table that is partitioned says so
$$;

-- The column that a foreign key leads to.  One half of a two-column key may say little:
-- a task's tenant_id points at a project, and the same change may add several for that
-- tenant.  Then it's followed to where the project's tenant_id points.
create function signoff.points_at(tbl regclass, col text) returns table (to_table regclass, to_column text)
language sql stable set search_path = pg_catalog, pg_temp as $$
    with recursive step as (
        select tbl as t, col collate "C" as c, 0 as depth, false as whole
        union
        select signoff.root_of(k.confrelid), there.attname::text, depth + 1, cardinality(k.conkey) = 1
          from step join pg_attribute here on here.attrelid = t and here.attname = c
                    join pg_constraint k on k.contype = 'f' and k.conrelid = t and here.attnum = any (k.conkey)
                    join pg_attribute there on there.attrelid = k.confrelid and there.attnum = k.confkey[array_position(k.conkey, here.attnum)]
         where not whole and depth < 5
    )
    select t, c from step where depth > 0 and (whole or signoff.makes_ids(t, c)) order by depth, whole desc, t::text collate "C", c limit 1
$$;

-- Two rehearsals of the same SQL should agree.  These are the columns where they
-- don't, with what the value seems to be: a time, an id the column makes up itself,
-- or a reference to a new row.  "same" holds the values that were in both.  Columns
-- that the owner has said may differ are always among them.
--
-- "guess" is for a reference that no foreign key declares.  The sequences of two tables
-- can be at the same number, so the value alone doesn't say which row is meant.  Out of
-- the columns whose new ids fit in both rehearsals, it's the one in the table that the
-- reference is named after, and if there is none, one in another table before one in its own.
create function signoff.late_columns(a jsonb, b jsonb, zone text default null) returns jsonb
language sql stable set search_path = pg_catalog, pg_temp as $$
    with cell as (
        select nth, n, r ->> 'table' as tbl, r -> 'before' = 'null' as added, r -> 'key' as key, e.key as col, e.value as v
          from (select 1 as nth, r, n from jsonb_array_elements(a) with ordinality x(r, n)
                union all select 2, r, n from jsonb_array_elements(b) with ordinality x(r, n)) s,
               jsonb_each(case when jsonb_typeof(r -> 'after') = 'object' then r -> 'after' else '{}' end) e
    ), col as (
        select tbl, col, tbl::regclass as rel from cell group by tbl, col
        having array_agg(v::text order by v::text collate "C") filter (where nth = 1)
               is distinct from array_agg(v::text order by v::text collate "C") filter (where nth = 2)
        union
        select tbl, unnest((signoff.rule_for(tbl::regclass)).may_differ), tbl::regclass from (select distinct r ->> 'table' as tbl from jsonb_array_elements(b) r) t
    ), what as (
        select k.tbl, k.col, signoff.name_of(f.to_table) as "to", f.to_column, t.typ = 'timestamp'::regtype as bare,
               case when k.col = any ((signoff.rule_for(rel)).may_differ) then 'open'
                    when t.typ in ('timestamptz'::regtype, 'timestamp'::regtype) then 'time'
                    when f.to_table is null and signoff.makes_ids(rel, k.col) then 'id'
                    else 'reference' end as kind,
               (select coalesce(jsonb_agg(v), '[]') from (select v from cell x where nth = 1 and x.tbl = k.tbl and x.col = k.col
                                                             intersect select v from cell y where nth = 2 and y.tbl = k.tbl and y.col = k.col) in_both) as same
          from col k join pg_attribute c on c.attrelid = rel and c.attname = k.col
          left join lateral (select coalesce(nullif(typbasetype, 0), oid) as typ from pg_type where oid = c.atttypid) t on true
          left join lateral signoff.points_at(rel, k.col) f on true
    ), adds as materialized (
        select tbl, col, signoff.name_of(signoff.root_of(tbl::regclass)) as root, signoff.makes_ids(tbl::regclass, col) as made
          from (select distinct tbl, col from cell where added) x
    ), home as materialized (
        select nth, n, tbl, col, root, v #>> '{}' as v, made, jsonb_build_object(col, v) = key as is_key
          from cell join adds using (tbl, col) where added and (made or jsonb_build_object(col, v) = key)
    ), loose as materialized (
        select w.tbl, w.col, nth, n, v #>> '{}' as v, count(*) over (partition by w.tbl, w.col) as of
          from what w join cell c using (tbl, col) where w.kind = 'reference' and w."to" is null and v <> 'null' and not w.same @> v
    ), guess as (
        select distinct on (l.tbl, l.col) l.tbl, l.col, h.root, h.col as root_column
          from loose l join home h using (nth, v),
               lateral (select lower(left(relname, greatest(length(relname) - 3, 3))) as stem from pg_class where oid = h.root::regclass) s
         group by l.tbl, l.col, l.of, h.root, h.col, stem having count(distinct (l.nth, l.n)) = l.of
         order by l.tbl, l.col, case when strpos(lower(l.col), stem) > 0 then length(stem) else 0 end desc, bool_or(h.tbl = l.tbl),
                  bool_or(h.made) desc, bool_or(h.is_key) desc, h.root collate "C", h.col collate "C"
    )
    select coalesce(jsonb_agg(jsonb_build_object('table', tbl, 'column', col, 'kind', kind, 'to', "to", 'to_column', to_column, 'same', same,
                                                 'guess', root, 'guess_column', root_column, 'zone', case when bare then zone end) order by tbl, col), '[]')
      from what left join guess using (tbl, col)
$$;

-- A time goes by how far it is from the start of the run.  A column without a time zone
-- holds whatever the clock on the wall said where the session thought it was, so that
-- is named too, unless it's UTC.
create function signoff.name_time(v jsonb, at timestamptz, zone text) returns text
language sql stable set search_path = pg_catalog, pg_temp set intervalstyle = 'postgres' as $$
    select 'when applied' || case when m = 0 then '' else case when m > 0 then ' + ' else ' - ' end || justify_hours(abs(m) * interval '1 minute') end
                          || case when zone !~* '(^|/)(utc|uct|gmt|zulu|universal)$' then ', ' || zone || ' time' else '' end
      from (select case when zone is null then (v #>> '{}')::timestamptz else (v #>> '{}')::timestamp at time zone zone end as t) a,
           lateral (select floor((extract(epoch from t) - extract(epoch from at) + 1) / 60) as m) b
     where isfinite(t)
$$;

-- What each of those values goes by.  An id goes by the new row it belongs to, and so
-- does every other value that is the same id, whether or not the schema says that it
-- refers to that row.  "whose" is the row's place in the list, and its number is put
-- before the name later.  Whatever can't be named stays as it is, and then it has to
-- come out the same by itself.
create type signoff.named as (n bigint, col text, kind text, name text, whose bigint);

create function signoff.name_late(rows jsonb, late jsonb, at timestamptz) returns setof signoff.named
language sql stable set search_path = pg_catalog, pg_temp as $$
    with r as (
        select n, r ->> 'table' as tbl, r -> 'key' as key, r -> 'before' as old, r -> 'after' as new from jsonb_array_elements(rows) with ordinality s(r, n)
    ), cell as (
        select r.n, r.tbl, l."column" as col, l.kind, l."to", l.to_column, l.guess, l.guess_column, l.zone, v
          from r join jsonb_to_recordset(late) l("table" text, "column" text, kind text, "to" text, to_column text, same jsonb,
                                                 guess text, guess_column text, zone text)
                   on l."table" = r.tbl,
               lateral (select r.new -> l."column" as v) v
         where l.kind = 'open' or v <> 'null' and v is distinct from r.old -> l."column" and not l.same @> v
    ), home as (       -- where a new id may belong: a column that makes them up, or one that is a new row's whole key
        select r.n, r.tbl, signoff.name_of(signoff.root_of(to_regclass(r.tbl))) as root, e.key as col, e.value as v, c.n is not null as made,
               jsonb_build_object(e.key, e.value) = r.key as is_key
          from r cross join lateral jsonb_each(r.new) e left join cell c on c.n = r.n and c.col = e.key and c.kind = 'id'
         where r.old = 'null'
    ), found as (
        select c.n, c.col, h.n as whose, ' in ' || h.tbl as name                                          -- by the foreign key
          from cell c join home h on h.root = c."to" and h.col = c.to_column and h.v = c.v where c.kind = 'reference'
        union all
        select n, col, n, '' from home where made and jsonb_typeof(v) = 'number'                          -- two sequences can be at the same number
        union all
        select n, col, whose, name from (                                                                 -- by the value, and then the same way for all that have it
            select c.n, c.col, h.n as whose, case when c.kind = 'id' and h.n = c.n and h.col = c.col then ''
                                                  else concat(' in ', h.tbl, case when not h.is_key then ' (' || h.col || ')' end) end as name,
                   rank() over (partition by c.n, c.col order by (h.root, h.col) = (c.guess, c.guess_column) desc,
                                c.kind = 'reference' and h.tbl = c.tbl, h.made desc, h.is_key desc, h.root, h.col) as best
              from cell c join home h on h.v #>> '{}' = c.v #>> '{}' and (h.made or h.is_key)
             where c.kind = 'reference' and c."to" is null or c.kind = 'id' and jsonb_typeof(c.v) <> 'number') f where best = 1
    )
    select n, col, 'id', name, whose from found
    union all
    select n, col, kind, case when kind = 'open' then 'may differ' else signoff.name_time(v, at, zone) end, null from cell where kind in ('open', 'time')
$$;

-- The rows with names in the place of values.  What may differ may do so on both sides.
create function signoff.put_names(rows jsonb, names signoff.named[]) returns jsonb
language sql stable set search_path = pg_catalog, pg_temp as $$
    with r as (
        select n, r -> 'table' as tbl, r -> 'key' as key, r -> 'before' as old, r -> 'after' as new from jsonb_array_elements(rows) with ordinality s(r, n)
    ), patch as (
        select r.n, coalesce(jsonb_object_agg(col, name) filter (where kind = 'open'), '{}') as o,
               coalesce(jsonb_object_agg(col, name) filter (where kind <> 'open'), '{}') as p
          from r left join unnest(names) c on c.n = r.n and name is not null group by r.n
    )
    select coalesce(jsonb_agg(jsonb_build_object('table', tbl, 'before', case when old = 'null' then old else old || o end,
                                                 'after', case when new = 'null' then new else new || p || o end,
                                                 'key', case when key = 'null' then key
                                                             else (select jsonb_object_agg(k, coalesce(p -> k, v)) from jsonb_each(key) e(k, v)) end) order by n), '[]')
      from r join patch using (n)
$$;

-- The rows in a form that comes out the same each time, and the form a reviewer is
-- shown.  New rows are numbered for it.  The order they were added in won't do, because
-- "insert ... select" follows the table it reads, and any update puts a row of that
-- table somewhere else.  So they are sorted by what they hold, and where that is the
-- same by what they refer to and what refers to them.
create function signoff.canonical(rows jsonb, late jsonb, at timestamptz) returns jsonb
language plpgsql stable strict security definer set search_path = pg_catalog, pg_temp set jit = off as $$
declare
    names signoff.named[] := array(select c from signoff.name_late(rows, late, at) c);
    ids signoff.named[] := array(select c from unnest(names) c where whose is not null);
    holds text[];      -- what each row holds, apart from ids
    mark bigint[];     -- the same with what it is connected to, a step further each time
    kinds int := 0;
    before int;
begin
    rows := signoff.put_names(rows, array(select c from unnest(names) c where whose is null));
    holds := array(select concat(r -> 'table', r -> 'before', case when r -> 'after' <> 'null' then (r -> 'after') - coalesce(cols, '{}') end)
                     from jsonb_array_elements(rows) with ordinality s(r, n)
                     left join (select i.n, array_agg(col) as cols from unnest(ids) i group by i.n) i using (n) order by n);
    mark := array(select hashtextextended(h, 0) from unnest(holds) with ordinality s(h, n) order by n);
    for step in 1 .. 20 loop
        before := kinds;
        kinds := (select count(distinct m) from unnest(mark) m);
        exit when kinds in (before, cardinality(mark));
        mark := array(select hashtextextended(concat_ws(' ', mark[n], string_agg(link, ' ' order by link collate "C")), 0)
                        from generate_series(1, cardinality(mark)) n
                        left join (select i.n, i.col || ' > ' || mark[i.whose] as link from unnest(ids) i where i.whose <> i.n
                                   union all select i.whose, i.col || ' < ' || mark[i.n] from unnest(ids) i where i.whose <> i.n) s using (n)
                       group by n order by n);
    end loop;
    return signoff.put_names(rows, array(
        with place as (
            select n, row_number() over (partition by r -> 'table' order by holds[n] collate "C", mark[n], n) as k
              from jsonb_array_elements(rows) with ordinality s(r, n) where n in (select whose from unnest(ids))
        )
        select distinct on (i.n, i.col) row(i.n, i.col, i.kind, 'new ' || k || i.name, i.whose)::signoff.named
          from unnest(ids) i join place on place.n = i.whose order by i.n, i.col, i.name collate "C", k));
end $$;

create function signoff.print_of(rows jsonb) returns text
language sql immutable set search_path = pg_catalog, pg_temp as $$
    select encode(sha256(convert_to(coalesce(string_agg(r::text, e'\n' order by r::text collate "C"), ''), 'UTF8')), 'hex') from jsonb_array_elements(rows) r
$$;

-- Where two such lists differ, by table and column.
create function signoff.unlike(was jsonb, now_is jsonb) returns text
language sql stable strict set search_path = pg_catalog, pg_temp as $$
    with r as (
        select nth, r ->> 'table' as tbl, r -> 'key' as key, r -> 'before' as old, r -> 'after' as new,
               row_number() over (partition by nth, r -> 'table', r -> 'key' order by n) as k
          from (select 1 as nth, r, n from jsonb_array_elements(was) with ordinality x(r, n)
                union all select 2, r, n from jsonb_array_elements(now_is) with ordinality x(r, n)) s
    ), pair as (
        select tbl, a.old as old, a.new as new, b.old as old_now, b.new as new_now,
               a.nth is null or b.nth is null or jsonb_typeof(a.old) <> jsonb_typeof(b.old) or jsonb_typeof(a.new) <> jsonb_typeof(b.new) as another
          from (select * from r where nth = 1) a full join (select * from r where nth = 2) b using (tbl, key, k)
    ), differs as (
        select distinct 'the rows it changes in ' || tbl as what from pair where another
        union
        select tbl || '.' || col from pair, lateral (select jsonb_object_keys(case when old = 'null' then new else old end) as col) c
         where not another and ((old -> col)::text is distinct from (old_now -> col)::text or (new -> col)::text is distinct from (new_now -> col)::text)
    )
    select array_to_string((array_agg(what order by what collate "C"))[1:5], ', ')
           || case when count(*) > 5 then ' and ' || count(*) - 5 || ' more' else '' end from differs
$$;


-- The service's side -------------------------------------------------------------

-- Two rehearsals in, one waiting change out.
create function signoff.propose(agent text, reason text, statements text[], a jsonb, b jsonb, traceparent text default null) returns signoff.change
language plpgsql security definer set search_path = pg_catalog, pg_temp set jit = off as $$
declare
    late jsonb := signoff.late_columns(a -> 'rows', b -> 'rows', b ->> 'zone');
    first jsonb := signoff.canonical(a -> 'rows', late, (a ->> 'at')::timestamptz);
    second jsonb := signoff.canonical(b -> 'rows', late, (b ->> 'at')::timestamptz);
    unsure jsonb;
    over record;
    c signoff.change;
begin
    if first = '[]' and second = '[]' then raise exception 'it changes nothing' using errcode = 'SO002'; end if;
    if signoff.print_of(first) <> signoff.print_of(second) then
        unsure := jsonb_path_query_first(signoff.late_columns(first, second), '$[*] ? (@.kind <> "open")');
        raise exception '%', case when jsonb_array_length(first) = jsonb_array_length(second) and unsure is not null
                                  then format('%s.%s gets a different value each time it runs, so there is nothing to approve. If that value doesn''t '
                                              'matter, whoever runs the database can say so: pg-signoff rule %1$s --may-differ %2$s',
                                              unsure ->> 'table', unsure ->> 'column')
                                  else 'it doesn''t change the same rows each time it runs, so there is nothing to approve' end using errcode = 'SO005';
    end if;
    select t.tbl, t.n, (signoff.rule_for(t.tbl)).max_rows as most into over
      from (select signoff.root_of((r ->> 'table')::regclass) as tbl, count(*) as n from jsonb_array_elements(second) r group by 1) t
     where t.n > (signoff.rule_for(t.tbl)).max_rows order by t.n desc limit 1;
    if found then
        raise exception 'it changes % rows in %, and the most allowed at once is %', over.n, signoff.name_of(over.tbl), over.most using errcode = 'SO002';
    end if;
    insert into signoff.change (agent, reason, statements, needs, rows, late, print, ran_at, traceparent, expires_at)
    values (agent, reason, statements, (select max((signoff.rule_for((r ->> 'table')::regclass)).approvals) from jsonb_array_elements(second) r),
            b -> 'rows', late, signoff.print_of(second), (b ->> 'at')::timestamptz, traceparent, now() + interval '1 day')
    returning * into c;
    return c;
end $$;

-- What a reviewer is shown, and what is compared: until a change is applied, its new
-- ids and times under the names canonical gives them.
create function signoff.shown(c signoff.change) returns jsonb language sql stable as $$
    select case when c.status = 'applied' then c.rows else signoff.canonical(c.rows, c.late, c.ran_at) end
$$;

-- An approval counts for the rows that were on the reviewer's screen, and for no others.
create function signoff.decide(change bigint, reviewer text, approve boolean, seen text, comment text default '') returns signoff.change
language plpgsql set search_path = pg_catalog, pg_temp as $$
declare c signoff.change;
begin
    select * into c from signoff.change x where x.id = decide.change for update;
    if not found then raise exception 'there is no change %', decide.change using errcode = 'SO004'; end if;
    if c.status = 'waiting' and c.expires_at < now() then
        update signoff.change x set status = 'expired', settled_at = now() where x.id = c.id returning * into c;
        return c;
    end if;
    if c.status <> 'waiting' then raise exception 'change % is already %', c.id, c.status using errcode = 'SO004'; end if;
    if seen is distinct from c.print then raise exception 'these aren''t the rows you were looking at' using errcode = 'SO004'; end if;
    insert into signoff.decision (change, reviewer, approve, comment, print) values (c.id, decide.reviewer, decide.approve, decide.comment, seen)
        on conflict on constraint decision_pkey do nothing;
    update signoff.change x set status = case when not decide.approve then 'rejected' else 'approved' end,
           settled_at = case when not decide.approve then now() end, note = case when not decide.approve then decide.comment end
     where x.id = c.id and (not decide.approve or (select count(*) from signoff.decision d where d.change = c.id and d.approve) >= c.needs)
    returning * into c;
    if not found then select * into c from signoff.change x where x.id = decide.change; end if;
    return c;
end $$;

-- What an agent may be told about a change: the columns it is allowed to read.
create function signoff.for_agent(rows jsonb) returns jsonb
language sql stable strict security definer set search_path = pg_catalog, pg_temp set jit = off as $$
    select coalesce(jsonb_agg(jsonb_build_object(
               'table', r ->> 'table',
               'key', (select jsonb_object_agg(k, v) from jsonb_each(nullif(r -> 'key', 'null')) e(k, v) where may.col @> array[k]),
               'did', case when jsonb_typeof(r -> 'before') = 'null' then 'added' when jsonb_typeof(r -> 'after') = 'null' then 'removed' else 'changed' end,
               'columns', (select jsonb_object_agg(k, case when may.col @> array[k] then jsonb_build_array(r -> 'before' -> k, r -> 'after' -> k)
                                                           else '"hidden from you"' end)
                             from jsonb_object_keys(case when jsonb_typeof(r -> 'after') = 'null' then r -> 'before' else r -> 'after' end) k
                            where r -> 'before' -> k is distinct from r -> 'after' -> k)) order by n), '[]')
      from jsonb_array_elements(rows) with ordinality s(r, n),
           lateral (select coalesce(array_agg(attname::text), '{}') as col from pg_attribute
                     where attrelid = signoff.root_of(to_regclass(r ->> 'table')) and attnum > 0 and not attisdropped
                       and has_column_privilege('signoff_agent', attrelid, attnum, 'select')) may
$$;


-- Who may do what -----------------------------------------------------------------

revoke all on all functions in schema signoff from public;
grant execute on function signoff.start, signoff.closing, signoff.finish to signoff_agent;
grant execute on function signoff.propose, signoff.decide, signoff.canonical, signoff.shown, signoff.for_agent, signoff.name_of to signoff_server;
grant select, insert, update on signoff.person to signoff_server;
grant select, update (status, note, settled_at, now_does) on signoff.change to signoff_server;
grant select, insert on signoff.decision to signoff_server;
grant select, insert (change, token_hash), delete on signoff.run to signoff_server;
grant select on signoff.rule, signoff.row_log to signoff_server;
