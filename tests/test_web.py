"""The reviewers' pages and the JSON API."""

import html
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from pg_signoff.core import Signoff
from pg_signoff.web import create_app, when

HOST = "http://localhost:8000"
CANCEL = "update orders set status = 'cancelled' where id = 1"


@pytest.fixture
def web(shop):
    with TestClient(create_app(Signoff(shop.server_dsn, shop.agent_dsn), HOST), base_url=HOST, follow_redirects=False) as client:
        yield client


@pytest.fixture
def rita(shop, web):
    answer = web.post("/login", data={"token": shop.s.add_person("reviewer", "Rita")}, headers={"Origin": HOST})
    assert (answer.status_code, answer.headers["location"]) == (303, "/")
    return web


def text(answer):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", answer.text)))


def test_nothing_is_shown_before_signing_in(shop, web):
    change = shop.propose(CANCEL)
    for method, path in (("get", "/"), ("get", f"/changes/{change['id']}"), ("post", f"/changes/{change['id']}")):
        answer = web.request(method, path, data={"decision": "approve", "print": change["print"]} if method == "post" else None)
        assert (answer.status_code, answer.headers["location"]) == (303, "/login")
    for path in ("/api/changes", f"/api/changes/{change['id']}"):
        assert web.get(path).status_code == 401
    assert web.post("/login", data={"token": "guess"}).status_code == 403
    assert shop.s.get(change["id"])["status"] == "waiting"


def test_reading_and_approving(shop, rita):
    change = shop.propose(CANCEL, reason="Customer 1 changed their mind")
    assert "Customer 1 changed their mind" in rita.get("/").text
    page = rita.get(f"/changes/{change['id']}")
    seen = text(page)
    assert "orders 1 changed" in seen
    assert "paid cancelled" in seen
    assert "12 13" in seen, "the stock that the trigger puts back"
    assert CANCEL in seen
    fields = dict(re.findall(r'name="(\w+)" value="([^"]+)"', page.text))
    answer = rita.post(
        f"/changes/{change['id']}",
        data={"print": fields["print"], "decision": "approve", "comment": "ok"},
        headers={"Origin": HOST},
    )
    assert answer.status_code == 303
    page = text(rita.get(answer.headers["location"]))
    assert "applied" in page
    assert "Rita approved it" in page
    assert "Approve these rows" not in page
    assert shop.one("select status from orders where id = 1") == "cancelled"


def test_new_ids_and_times_on_the_page(shop, rita):
    change = shop.propose(
        "with o as (insert into orders (customer_id) values (2) returning id) insert into order_lines select id, 3, 2 from o"
    )
    page = text(rita.get(f"/changes/{change['id']}"))
    for words in ("new 1 in orders", "when applied", "New ids and times in italics"):
        assert words in page
    real = next(r["after"]["id"] for r in change["rows"] if r["table"] == "public.orders")
    assert f">{real}<" not in rita.get(f"/changes/{change['id']}").text, "the id from the rehearsal will never exist"
    plain = shop.propose("update products set stock = 11 where id = 1")
    assert "All of this has to come out exactly as shown" in text(rita.get(f"/changes/{plain['id']}"))


def test_rejecting_with_a_reason(shop, rita):
    change = shop.propose(CANCEL)
    rita.post(f"/changes/{change['id']}", data={"print": change["print"], "decision": "reject", "comment": "Ask them first"})
    page = text(rita.get(f"/changes/{change['id']}"))
    assert "The reason given: Ask them first" in page
    assert "What it would have done" in page
    assert shop.one("select status from orders where id = 1") == "paid"


def test_a_page_that_is_out_of_date(shop, rita):
    change = shop.propose(CANCEL)
    answer = rita.post(f"/changes/{change['id']}", data={"print": "0" * 64, "decision": "approve"})
    assert answer.status_code == 409
    assert "These aren't the rows you were looking at" in text(answer)
    assert shop.s.get(change["id"])["status"] == "waiting"


def test_a_stale_change_shows_both(shop, rita):
    change = shop.propose("update products set stock = stock - 5 where id = 2")
    shop.do("update products set stock = 9 where id = 2")
    rita.post(f"/changes/{change['id']}", data={"print": change["print"], "decision": "approve"})
    page = text(rita.get(f"/changes/{change['id']}"))
    assert "Not applied: it no longer does what was approved" in page
    assert page.index("What was approved") < page.index("5 0") < page.index("What it would do now") < page.index("9 4")


def test_waiting_for_a_second_person(shop, rita):
    shop.do("insert into signoff.rule (tbl, approvals) values ('orders', 2)")
    change = shop.propose(CANCEL)
    assert "2 people have to approve this one" in text(rita.get(f"/changes/{change['id']}"))
    rita.post(f"/changes/{change['id']}", data={"print": change["print"], "decision": "approve"})
    page = text(rita.get(f"/changes/{change['id']}"))
    assert "You have approved this. It needs 2 people" in page
    assert "Approve these rows" not in page


def test_nothing_an_agent_writes_becomes_markup(shop, rita):
    nasty = """<script>alert(1)</script><img src=x onerror=alert(1)>"'{{1234*5678}}"""
    shop.do("update products set name = %s where id = 2", nasty)
    change = shop.s.propose(
        nasty, nasty, [f"update products set name = name || '{nasty.replace(chr(39), chr(39) * 2)}' /* {nasty} */ where id = 2"]
    )
    shop.s.decide(change["id"], nasty, False, change["print"], nasty)
    for page in (rita.get("/"), rita.get(f"/changes/{change['id']}")):
        assert nasty in html.unescape(page.text)
        assert "<script" not in page.text
        assert "<img" not in page.text
        assert str(1234 * 5678) not in page.text


def test_times_say_which_zone_they_are_in():
    assert when(datetime(2027, 1, 1, 9, 5, tzinfo=ZoneInfo("America/New_York"))) == "09:05 EST on 1 January 2027"


def test_text_that_reads_differently_from_what_it_is(shop, rita):
    change = shop.s.propose("tester", "harmless\u202egnihtemos", ["update products set name = 'Ket\u200btle\u2066' where id = 1"])
    page = text(rita.get(f"/changes/{change['id']}"))
    assert "harmless [U+202E] gnihtemos" in page
    assert page.count("Ket [U+200B] tle [U+2066]") == 2, "in the row and in the SQL"


def test_values_of_all_sorts(shop, rita):
    shop.table(
        "docs",
        "id int primary key, body text, tags jsonb, seen jsonb",
        """(1, repeat('word ', 20000) || 'end', '{"नाम": "आशा"}', '{"lang": "ne"}')""",
    )
    shop.do("insert into signoff.rule (tbl, may_differ) values ('docs', '{seen}')")
    change = shop.propose("""update docs set body = replace(body, 'end', 'fin'), tags = tags || '{"n": 1.50}'""")
    page = rita.get(f"/changes/{change['id']}")
    seen = text(page)
    assert "99,955 characters stay the same" in seen
    assert "word word end fin {" in seen, "of a long text, the part that changes"
    assert '{"नाम": "आशा"} {"n": 1.50, "नाम": "आशा"}' in seen
    assert '{"lang": "ne"}, or whatever it is by then' in seen
    assert len(page.text) < 10_000


def test_forms_from_other_sites(shop, rita):
    change = shop.propose(CANCEL)
    form = {"print": change["print"], "decision": "approve"}
    for origin in ("https://evil.example", "null", "http://localhost:9999", "http://localhost:8000.evil.example"):
        assert rita.post(f"/changes/{change['id']}", data=form, headers={"Origin": origin}).status_code == 403
    assert shop.s.get(change["id"])["status"] == "waiting"


def test_headers_and_cookie(shop, web):
    answer = web.post("/login", data={"token": shop.s.add_person("reviewer", "Rita")})
    cookie = answer.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    page = web.get("/login")
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert page.headers["referrer-policy"] == "same-origin", (
        "with no-referrer, browsers send 'Origin: null' and nobody could sign in"
    )
    assert page.headers["cache-control"] == "no-store"
    with TestClient(
        create_app(Signoff(shop.server_dsn, shop.agent_dsn), "https://review.example"), base_url="https://review.example"
    ) as https:
        assert (
            "secure"
            in https.post("/login", data={"token": shop.s.add_person("reviewer", "Sam")}, follow_redirects=False)
            .headers["set-cookie"]
            .lower()
        )


def test_signing_out_and_being_removed(shop, rita):
    assert rita.get("/").status_code == 200
    shop.do("update signoff.person set active = false")
    assert rita.get("/").status_code == 303
    shop.do("update signoff.person set active = true")
    assert rita.post("/logout").status_code == 303
    assert rita.get("/").status_code == 303


def test_the_api(shop, web):
    auth = {"Authorization": f"Bearer {shop.s.add_person('reviewer', 'Rita')}"}
    change = shop.propose("insert into refunds (order_id, amount) values (1, 24.50)")
    assert [c["id"] for c in web.get("/api/changes", headers=auth).json()] == [change["id"]]
    read = web.get(f"/api/changes/{change['id']}", headers=auth).json()
    assert (read["rows"][0]["after"]["id"], read["rows"][0]["after"]["amount"]) == ("new 1", "24.50")
    url = f"/api/changes/{change['id']}/decision"
    assert web.post(url, headers=auth, json={"decision": "maybe", "print": "x"}).status_code == 422
    assert web.post(url, headers=auth, json={"decision": "approve", "print": "x"}).status_code == 409
    done = web.post(url, headers=auth, json={"decision": "approve", "print": read["print"]}).json()
    assert done["status"] == "applied"
    assert web.post(url, headers=auth, json={"decision": "approve", "print": read["print"]}).status_code == 409
    assert web.get(f"/api/changes/{change['id']}", headers=auth).json()["decisions"][0]["reviewer"] == "Rita"
    assert web.get("/api/changes?waiting=false", headers=auth).json()[0]["id"] == change["id"]
    assert web.get("/api/changes/999", headers=auth).status_code == 404
    assert web.get("/healthz").json() == {"waiting": 0}
    assert web.get("/api").status_code == 200
    assert set(web.get("/api/openapi.json").json()["paths"]) == {
        "/api/changes",
        "/api/changes/{change}",
        "/api/changes/{change}/decision",
        "/healthz",
    }


def test_pages_that_do_not_exist(rita):
    assert rita.get("/changes/999").status_code == 404
    assert "There is no change 999" in text(rita.get("/changes/999"))
    assert rita.get("/changes/nope").status_code == 422
    assert rita.get("/style.css").headers["content-type"].startswith("text/css")
