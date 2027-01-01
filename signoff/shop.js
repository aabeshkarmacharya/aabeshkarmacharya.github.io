// The shop and pg-signoff's rules in one PostgreSQL database. The Python server does the same
// steps in the same order: run the change twice and roll it back, wait for a decision, run it again.

const HELPERS = `
create schema page;
create function page.plain(j jsonb) returns jsonb language sql immutable as $$
  select case when jsonb_typeof(j) = 'object' then
    (select jsonb_object_agg(k, case when jsonb_typeof(v) = 'number' then to_jsonb(v #>> '{}') else v end) from jsonb_each(j) e(k, v)) else j end $$;
create function page.plain_rows(rows jsonb) returns jsonb language sql immutable as $$
  select jsonb_agg(jsonb_build_object('table', r -> 'table', 'key', page.plain(r -> 'key'), 'before', page.plain(r -> 'before'), 'after', page.plain(r -> 'after')) order by n)
    from jsonb_array_elements(rows) with ordinality s(r, n) $$;`;
const CHANGE = `select (c).id, (c).status, (c).note, (c).print, page.plain_rows((c).rows) as rows, page.plain_rows(signoff.shown(c)) as shown,
  page.plain_rows((c).now_does) as now_rows, page.plain_rows(signoff.canonical((c).now_does, (c).late, (c).settled_at)) as now_shown`;
const EVERYTHING = `select md5(string_agg(t, '')) as sum from (select x::text as t from products x union all select x::text from orders x
  union all select x::text from order_lines x union all select x::text from customers x union all select x::text from refunds x order by 1) s`;
const json = (text) => JSON.parse(text);

// Statements end at a semicolon, unless it's inside quotes or a comment.
function split(sql) {
  const found = [""];
  for (const [piece] of sql.matchAll(/'(?:[^']|'')*'|"(?:[^"]|"")*"|\$(\w*)\$[^]*?\$\1\$|--[^\n]*|\/\*[^]*?\*\/|[^]/g)) {
    if (piece === ";") found.push("");
    else found[found.length - 1] += piece;
  }
  return found.map((s) => s.replace(/^(?:\s|--[^\n]*|\/\*[^]*?\*\/)+/, "").trim()).filter(Boolean);
}

export async function openShop(PGlite, files, options = {}) {
  const db = await PGlite.create({ parsers: { 114: json, 3802: json }, ...options });
  await db.exec("set session authorization postgres; create role signoff_server; create role signoff_agent;");
  await db.exec(files.shop);
  await db.exec(files.schema);
  await db.exec(files.grants);
  await db.exec(HELPERS);

  const one = async (sql, params) => (await db.query(sql, params)).rows[0];

  async function run(statements, change = null) {
    const token = Array.from(crypto.getRandomValues(new Uint8Array(24)), (b) => b.toString(16).padStart(2, "0")).join("");
    const { id } = await one("insert into signoff.run (change, token_hash) values ($1, sha256(convert_to($2, 'UTF8'))) returning id", [change, token]);
    await db.exec("begin; set local session authorization signoff_agent");
    try {
      await db.query("select signoff.start($1, $2)", [id, token]);
      for (const sql of statements) await db.query(sql);
      await db.query("select signoff.closing($1, $2)", [id, token]);
      await db.exec("set constraints all immediate");
      const { did, verdict } = await one("select f::text as did, f ->> 'verdict' as verdict from signoff.finish($1, $2) f", [id, token]);
      await db.exec(verdict === "applied" ? "commit" : "rollback");
      return { verdict, did };
    } catch (error) {
      await db.exec("rollback");
      throw error;
    }
  }

  const look = (id) => one(`${CHANGE} from (select c from signoff.change c where id = $1) x`, [id]);

  return {
    async propose(reason, sql) {
      const statements = split(sql);
      for (const s of statements) {
        const word = (s.match(/^[a-z]+/i) || [""])[0].toLowerCase();
        if (!["insert", "update", "delete", "merge", "with"].includes(word)) throw new Error("only INSERT, UPDATE, DELETE and MERGE can be proposed");
      }
      if (!statements.length) throw new Error("there is no SQL in it");
      const a = await run(statements), b = await run(statements);
      const { id } = await one("select (c).id from signoff.propose('agent', $1, $2::text[], $3::jsonb, $4::jsonb, null) c", [reason, statements, a.did, b.did]);
      return look(id);
    },

    async decide(change, approve) {
      await db.query("select signoff.decide($1, 'you', $2, $3, '')", [change.id, approve, change.print]);
      if (approve) {
        const { statements } = await one("select statements from signoff.change where id = $1", [change.id]);
        try {
          const { verdict, did } = await run(statements, change.id);
          if (verdict !== "applied") {
            await db.query("update signoff.change set status = 'stale', settled_at = now(), now_does = $1::jsonb -> 'rows', note = 'it no longer does what was approved' where id = $2", [did, change.id]);
          }
        } catch (error) {
          await db.query("update signoff.change set status = 'failed', settled_at = now(), note = $1 where id = $2", [error.message, change.id]);
        }
      }
      return look(change.id);
    },

    sell: () => db.exec("update products set stock = stock - 1 where id = 1"),

    // The one connection here belongs to the owner, who can become anybody and come back. An agent
    // on a server has a login of its own and can't, so that's the one thing to stop here.
    async asAgent(sql) {
      if (/session[\s_"]*authorization/i.test(sql)) return { login: true };
      const before = await one(EVERYTHING);
      let said = null;
      await db.exec("set session authorization signoff_agent");
      try {
        await db.exec(sql);
        await db.exec("commit");
      } catch (error) {
        said = error.message;
        await db.exec("rollback");
      }
      await db.exec("reset all; set session authorization postgres");
      return { said, changed: (await one(EVERYTHING)).sum !== before.sum };
    },

    async tables() {
      return {
        products: (await db.query("select id, name, price::text, stock from products order by id")).rows,
        orders: (await db.query("select o.id, c.name as customer, o.status, o.total::text from orders o join customers c on c.id = o.customer_id order by o.id")).rows,
        customers: (await db.query("select id, name, plan from customers order by id")).rows,
      };
    },

    version: async () => (await one("select split_part(version(), ' (', 1) as v")).v,
    close: () => db.close(),
  };
}
