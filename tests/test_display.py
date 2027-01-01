"""What a reviewer reads.  Two values that aren't the same must never look it."""

import html
import json
import random
import re
from functools import partial

import pytest

from pg_signoff.core import Exact
from pg_signoff.display import by_table, cell, changed, plain_sight, shown, written

read = partial(json.loads, parse_float=Exact)


def words(markup):
    """Without the tags, and with [- -] and {+ +} around what goes and comes."""
    text = str(markup).replace("<del>", "[-").replace("</del>", "-]").replace("<ins>", "{+").replace("</ins>", "+}")
    return html.unescape(re.sub(r"<[^>]+>", "", text))


@pytest.mark.parametrize(
    "old, new, seen",
    [
        ('"paid"', '"new"', "[-paid-] {+new+}"),
        ("24.5", "24.50", "[-24.5-] {+24.50+}"),
        ("null", '"a"', "[-null-] {+a+}"),
        # would look the same
        ("24.5", '"24.5"', '[-24.5-] {+"24.5"+}'),
        ("true", '"true"', '[-true-] {+"true"+}'),
        ("null", '"null"', '[-null-] {+"null"+}'),
        ('""', '"empty"', '[-""-] {+"empty"+}'),
        ('"Kettle"', '"Kettle "', '[-"Kettle"-] {+"Kettle[space]"+}'),
        ('"a b"', '"a   b"', '"a[space][-b"-] {+[2 spaces]b"+}'),
        ('"a b"', '"a\\tb"', '[-"a[space]b"-] {+"a\\tb"+}'),
        ('"caf\u00e9"', '"cafe\u0301"', '[-"caf[U+00E9]"-] {+"cafe[U+0301]"+}'),
        ('"Ⅳ"', '"IV"', '[-"[U+2163]"-] {+"IV"+}'),
        # a value inside another
        ('{"a": 1, "b": "x"}', '{"a": "1", "b": "x"}', '[-{"a": 1, "b": "x"}-] {+{"a": "1", "b": "x"}+}'),
        ('{"नाम": "आशा", "n": 24.50}', "[]", '[-{"नाम": "आशा", "n": 24.50}-] {+[]+}'),
    ],
)
def test_what_goes_and_what_comes(old, new, seen):
    assert words(changed(read(old), read(new))) == seen


@pytest.mark.parametrize(
    "old, new", [("24.5", '"24.5"'), ('{"n": 24.5}', '{"n": "24.5"}'), ("[1]", "[true]"), ("1", "1.0"), ("null", '""')]
)
def test_what_python_takes_for_the_same(old, new):
    """A reviewer has to see it, and the column has to come first, like any other that changes."""
    for a, b in ((old, new), (new, old)):
        seen = cell("changed", read(a), read(b), None)
        assert "<del>" in seen.html and "<ins>" in seen.html and seen.matters and seen.kind == ""


def test_one_word_in_a_long_text():
    text = " ".join(f"word{i}" for i in range(20_000))
    seen = words(changed(text, text.replace(" word7000 ", " WORD7000 ")))
    assert "word6999 [-word7000-] {+WORD7000+} word7001" in seen
    assert len(seen) < 250
    left_out = [int(n.replace(",", "")) for n in re.findall(r"([\d,]+) characters stay the same", seen)]
    there = len(re.sub(r"[\d,]+ characters stay the same ?", "", seen).replace("[-word7000-] {+WORD7000+}", "word7000").strip())
    assert sum(left_out) + there == len(text), "every character is accounted for"
    assert re.fullmatch(r"[\d,]+ characters stay the same word\d+ .* word\d+ [\d,]+ characters stay the same", seen), (
        "whole words"
    )


def test_a_long_text_that_is_all_new_is_there_in_full():
    text = "".join(random.Random(1).choices("abcdefgh \n", k=5000)).strip()
    assert words(shown(text)) == f"{text}{len(text):,} characters"
    assert "the first 20,000 of 90,000 characters" in words(shown("x" * 90_000))


def test_a_value_on_its_own():
    for value, seen in (
        (None, "null"), ("", "empty"), ("null", "null"), (False, "false"), (0, "0"), ("  a b\n", "[2 spaces]a b[new line]"), ("   ", "[3 spaces]"),
        (Exact("0.10"), "0.10"), ({"a": [Exact("1.0"), None, "é<\u202e"]}, '{"a": [1.0, null, "é<[U+202E]"]}'),
    ):  # fmt: skip
        assert words(shown(value)) == seen
    assert str(shown(None)) != str(shown("null")), "a null is in italics"
    assert str(shown("<b>")) == "&lt;b&gt;"


def row(before, after, **key):
    return {"table": "public.t", "key": key or None, "before": before, "after": after}


def test_columns_that_may_differ():
    """One that the change doesn't touch isn't struck out, and the value reads like any other."""
    rows = [row({"id": 1, "a": "x", "seen": {"lang": "ne"}, "n": 1}, {"id": 1, "a": "y", "seen": {"lang": "ne"}, "n": 2}, id=1)]
    named = [
        row(
            {"id": 1, "a": "x", "seen": "may differ", "n": "may differ"},
            {"id": 1, "a": "y", "seen": "may differ", "n": "may differ"},
            id=1,
        )
    ]
    (table,) = by_table(rows, named)
    assert table["columns"] == ["id", "a", "n", "seen"], "the key, what changes, and then the rest"
    cells = table["rows"][0]["cells"]
    assert {c: (words(cells[c].html), cells[c].kind) for c in cells} == {
        "id": ("1", "same"),
        "a": ("[-x-] {+y+}", ""),
        "seen": ('{"lang": "ne"}, or whatever it is by then', "open"),
        "n": ("[-1-] 2, or whatever it is by then", "open"),
    }


def test_no_two_values_look_the_same():
    """Any two that differ are shown in a way that differs, whatever they are made of."""
    pick = random.Random(7)
    bits = [
        "a",
        "b",
        " ",
        "  ",
        "\t",
        "\n",
        "\r",
        "1",
        "1.0",
        "null",
        "é",
        "e\u0301",
        "\u200b",
        "\u00a0",
        '"',
        "\\",
        "[space]",
        "true",
    ]
    made = [None, True, 1, Exact("1.0"), "", [], {}, [None], ["1"], [1], {"a": None}, {"a": 1}, {"a": "1"}]
    made += ["".join(pick.choices(bits, k=pick.randint(1, 5))) for _ in range(300)]
    for _ in range(20_000):
        old, new = pick.choice(made), pick.choice(made)
        if written(old) != written(new):
            seen = str(changed(old, new))
            gone, come = re.sub(r"<ins>.*?</ins>", "", seen, flags=re.S), re.sub(r"<del>.*?</del>", "", seen, flags=re.S)
            assert gone.replace("del>", "ins>").strip() != come.strip(), (old, new, seen)


def test_text_that_reads_differently_from_what_it_is():
    assert plain_sight("harmless\u202egnihtemos") == 'harmless<span class="sign">[U+202E]</span>gnihtemos'
    assert plain_sight("[U+202E]") == "[U+202E]", "a text that only says so looks different"
    assert plain_sight("Żółć नेपाल 日本 é\n\t👍") == "Żółć नेपाल 日本 é\n\t👍"
