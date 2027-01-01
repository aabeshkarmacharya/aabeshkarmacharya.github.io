"""What an agent sees through MCP, in memory and over HTTP."""

import json
import socket
import threading
import time
from contextlib import asynccontextmanager

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from pg_signoff.core import Signoff
from pg_signoff.tools import build
from pg_signoff.web import create_app

pytestmark = pytest.mark.anyio


async def call(client, tool, **args):
    result = await client.call_tool(tool, args)
    if result.is_error:
        return result.content[0].text.removeprefix(f"Error executing tool {tool}: ")
    return result.structured_content.get("result", result.structured_content)


@pytest.fixture
def server(shop):
    return build(shop.s, lambda: "claude", "https://review.example")


async def test_there_is_no_tool_that_approves(server):
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {"describe_tables", "run_query", "propose_change", "check_change", "withdraw_change"}
    assert not any("approve" in json.dumps(t.input_schema) for t in tools.values())
    assert [n for n, t in tools.items() if t.annotations.read_only_hint] == ["describe_tables", "run_query", "check_change"]
    assert all(t.description and t.output_schema for t in tools.values())


async def test_the_tables_as_the_agent_may_use_them(server):
    async with Client(server) as client:
        tables = {t["table"]: t for t in await call(client, "describe_tables")}
    assert set(tables) == {"public.customers", "public.orders", "public.order_lines", "public.products", "public.refunds"}
    customers = tables["public.customers"]
    assert [c["name"] for c in customers["columns"]] == ["id", "name", "plan", "updated_at"], "no email"
    orders = tables["public.orders"]
    filled_in = {c["name"]: (c["required"], c.get("filled_in_with")) for c in orders["columns"]}
    assert filled_in["id"] == (False, "the next id"), "or agents make ids up"
    assert filled_in["customer_id"] == (True, None)
    assert filled_in["status"] == (False, "'new'::text")
    assert len(orders["triggers"]) == 1, "the shop's own, and not the ones that do the recording"
    assert "restock()" in orders["triggers"][0]
    assert {c["name"]: c["may_change"] for c in customers["columns"]} == {
        "id": False,
        "name": True,
        "plan": True,
        "updated_at": False,
    }
    assert (customers["may_add"], customers["may_remove"], customers["approvals_needed"]) == (False, True, 1)
    assert "PRIMARY KEY (id)" in customers["constraints"]


async def test_only_the_tables_it_asks_for(shop, server):
    async with Client(server) as client:
        assert [t["table"] for t in await call(client, "describe_tables", tables=["orders", "public.refunds"])] == [
            "public.orders",
            "public.refunds",
        ]
        assert await call(client, "describe_tables", tables=["orders", "ordres"]) == "you can't read a table called ordres"
        shop.do("".join(f"create table t{i} (id int); grant select on t{i} to signoff_agent;" for i in range(26)))
        many = await call(client, "describe_tables")
        assert (len(many), many[0]) == (31, {"table": "public.customers"}), "a description of each would fill the agent's memory"
        assert "columns" in (await call(client, "describe_tables", tables=["t7"]))[0]


async def test_values_come_as_postgresql_writes_them(shop, server):
    """So they can go back into the next statement, and nothing is a surprise."""
    async with Client(server) as client:
        read = await call(
            client,
            "run_query",
            sql="""select 24.50, 1e100::float8, 'nan'::float8, 7, true, null, '{"a": [1]}'::jsonb, int4range(1, 5), '{[1,3),[5,8)}'::int4multirange, '\\x00ff'::bytea,
                          'infinity'::timestamptz, interval '32 days 3 hours', array[1, 2], array['a b', null], date '2027-01-01', (1, 'x'), '10.0.0.0/8'::cidr""",
        )
    assert read["rows"] == [
        ["24.50", "1e+100", "NaN", 7, True, None, {"a": [1]}, "[1,5)", "{[1,3),[5,8)}", "\\x00ff", "infinity", "32 days 03:00:00", "{1,2}", '{"a b",NULL}', "2027-01-01", "(1,x)", "10.0.0.0/8"]
    ]  # fmt: skip


async def test_a_change_from_start_to_finish(shop, server):
    async with Client(server) as client:
        rows = await call(client, "run_query", sql="select id, total from orders where status = 'new'")
        assert rows == {"columns": ["id", "total"], "rows": [[3, "18.00"]], "more": False}
        change = await call(
            client,
            "propose_change",
            reason="Customer asked to cancel",
            statements=["update orders set status = 'cancelled' where id = 3"],
        )
        assert (change["status"], change["review_at"]) == ("waiting", f"https://review.example/changes/{change['change']}")
        assert change["rows"] == [
            {"table": "public.orders", "key": {"id": 3}, "did": "changed", "columns": {"status": ["new", "cancelled"]}},
            {"table": "public.products", "key": {"id": 2}, "did": "changed", "columns": {"stock": [5, 6]}},
        ]
        assert shop.one("select status from orders where id = 3") == "new"
        threading.Timer(0.4, lambda: shop.approve(shop.s.get(change["change"]))).start()
        began = time.monotonic()
        done = await call(client, "check_change", change=change["change"], wait_seconds=20)
        assert done["status"] == "applied"
        assert 0.3 < time.monotonic() - began < 5, "it waits for the answer, and no longer"
    assert shop.one("select status from orders where id = 3") == "cancelled"


async def test_what_went_wrong_is_said_plainly(shop, server):
    async with Client(server) as client:
        refused = await call(client, "run_query", sql="select * from customers")
        assert refused == (
            "permission denied for table customers. describe_tables lists the columns you may use."
            " Name them, because * asks for the others as well"
        ), "or the agent thinks that it can't read the table at all"
        assert await call(client, "run_query", sql="select email from customers") == refused
        assert await call(
            client, "propose_change", reason="testing", statements=["delete from customers where email like 'a%'"]
        ) == (f"Not proposed: {refused}")
        assert "propose it" in await call(client, "run_query", sql="delete from orders")
        assert (await call(client, "run_query", sql="select nope from orders")).startswith('column "nope" does not exist')
        assert await call(client, "propose_change", reason="testing", statements=["update orders set status = 'gone'"]) == (
            'Not proposed: new row for relation "orders" violates check constraint "orders_status_check"'
        )
        assert "only INSERT, UPDATE, DELETE and MERGE" in await call(
            client, "propose_change", reason="testing", statements=["drop table orders"]
        )
        assert await call(client, "check_change", change=999) == "there is no change 999"


async def test_being_turned_down_and_going_stale(shop, server):
    async with Client(server) as client:
        change = await call(
            client, "propose_change", reason="testing", statements=["update orders set status = 'paid' where id = 3"]
        )
        shop.s.decide(change["change"], "Rita", False, shop.s.get(change["change"])["print"], "Wrong order")
        told = await call(client, "check_change", change=change["change"])
        assert (told["status"], told["comment"]) == ("rejected", "Wrong order")
        change = await call(
            client, "propose_change", reason="testing", statements=["update products set stock = stock - 5 where id = 2"]
        )
        shop.do("update products set stock = 9 where id = 2")
        shop.approve(shop.s.get(change["change"]))
        told = await call(client, "check_change", change=change["change"])
        assert (told["status"], told["does_now"][0]["columns"]["stock"]) == ("stale", [9, 4])
        change = await call(client, "propose_change", reason="testing", statements=["update products set stock = 1 where id = 2"])
        assert (await call(client, "withdraw_change", change=change["change"]))["status"] == "withdrawn"


async def test_one_agent_cannot_see_anothers_changes(shop, server):
    change = shop.propose("update orders set status = 'paid' where id = 3")  # by "tester"
    async with Client(server) as client:
        assert await call(client, "check_change", change=change["id"]) == f"there is no change {change['id']}"
        assert await call(client, "withdraw_change", change=change["id"]) == f"there is no change {change['id']}"
    assert shop.s.get(change["id"])["status"] == "waiting"


# Over HTTP ----------------------------------------------------------------------------------------


@pytest.fixture
def url(shop):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    address = f"http://127.0.0.1:{port}"
    app = create_app(Signoff(shop.server_dsn, shop.agent_dsn), address)
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield address
    server.should_exit = True
    thread.join(20)
    assert not thread.is_alive()


@asynccontextmanager
async def connected(url, token):
    async with (
        httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as http,
        Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client,
    ):
        yield client


async def test_over_http_each_agent_goes_by_its_token(shop, url):
    first, second = shop.s.add_person("agent", "first"), shop.s.add_person("agent", "second")
    async with connected(url, first) as one, connected(url, second) as two:
        change = await call(
            one, "propose_change", reason="testing", statements=["update orders set status = 'paid' where id = 3"]
        )
        assert shop.s.get(change["change"])["agent"] == "first"
        assert await call(two, "check_change", change=change["change"]) == f"there is no change {change['change']}"
        other = await call(two, "propose_change", reason="testing", statements=["update products set stock = 3 where id = 1"])
        assert shop.s.get(other["change"])["agent"] == "second"
        shop.approve(shop.s.get(change["change"]))
        assert (await call(one, "check_change", change=change["change"]))["status"] == "applied"


async def test_over_http_nobody_gets_in_without_an_agents_token(shop, url):
    reviewer = shop.s.add_person("reviewer", "Rita")
    hello = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Accept": "application/json, text/event-stream"}
    async with httpx2.AsyncClient() as http:
        for auth in (
            {},
            {"Authorization": "Bearer nope"},
            {"Authorization": f"Bearer {reviewer}"},
            {"Authorization": f"Basic {reviewer}"},
            {"Cookie": f"signoff={reviewer}"},
        ):
            answer = await http.post(f"{url}/mcp", json=hello, headers=headers | auth)
            assert (answer.status_code, answer.headers["www-authenticate"]) == (401, "Bearer")
        agent = {"Authorization": f"Bearer {shop.s.add_person('agent', 'a')}"}
        assert (
            await http.post(f"{url}/mcp", json=hello, headers=headers | agent | {"Origin": "https://evil.example"})
        ).status_code == 403
        assert (await http.post(f"{url}/mcp", json=hello, headers=headers | agent | {"Host": "evil.example"})).status_code == 421
        assert (await http.get(f"{url}/api/changes", headers=agent)).status_code == 401
