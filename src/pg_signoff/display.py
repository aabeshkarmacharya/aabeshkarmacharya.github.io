"""How a change's rows look to a reviewer.

Every difference has to be visible, and nothing may read as something that it isn't.
"""

import json
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from markupsafe import Markup, escape

from pg_signoff.core import Exact, Row

LONG = 120  # characters.  Of anything longer that changes, only the part that does is shown
AROUND = 50  # with this much of what is on either side
TALL = 600  # what is longer than this gets a scroll bar
MOST = 20_000  # and the page stops here, and says so

NULL, EMPTY = Markup("<i>null</i>"), Markup("<i>empty</i>")
GOES, COMES = Markup("<del>{}</del>"), Markup("<ins>{}</ins>")
SIGN = Markup('<span class="sign">[{}]</span>')
HIDDEN = ("Cc", "Cf", "Co", "Cn", "Zl", "Zp")


def signs(text: str, pattern: str) -> Markup:
    """Put a name in the place of every character that matches, in a style that no text can imitate."""

    def name(run: str) -> str:
        if run[0] == " ":
            return "space" if len(run) == 1 else f"{len(run)} spaces"
        return {"\n": "new line", "\t": "tab"}.get(run, f"U+{ord(run):04X}")

    pieces = re.split(f"({pattern})", text)  # every second one is a match
    return Markup("").join(SIGN.format(name(piece)) if i % 2 else piece for i, piece in enumerate(pieces))


def plain_sight(text: object) -> Markup:
    """Spell out characters that would make text read differently from what it is, such as a right-to-left override."""
    hidden = "".join(ch for ch in set(str(text)) if unicodedata.category(ch) in HIDDEN and ch not in "\n\t")
    return signs(str(text), f"[{re.escape(hidden)}]") if hidden else escape(str(text))


def spelled(text: str) -> Markup:
    """Spell out every space and every character that isn't ASCII."""
    return signs(text, r" +|[^\x21-\x7e]")


def ends(text: str) -> Markup:
    """Spell out white space at either end, where nobody would see it."""
    inner = text.strip()
    start = text.index(inner)
    return spelled(text[:start]) + plain_sight(inner) + spelled(text[start + len(inner) :])


def written(value: Any) -> str:
    """JSON with the letters as they are, and decimals with the digits that PostgreSQL gave them."""
    if isinstance(value, Exact):
        return str(value)
    if isinstance(value, dict):
        return "{" + ", ".join(f"{written(k)}: {written(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(written(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def text_of(value: Any) -> str:
    return value if isinstance(value, str) else written(value)


def small(words: str) -> Markup:
    return Markup("<small>{}</small>").format(words)


def boxed(text: str, sight: Callable[[str], Markup]) -> Markup:
    if len(text) <= TALL:
        return sight(text)
    length = f"{len(text):,} characters" if len(text) <= MOST else f"the first {MOST:,} of {len(text):,} characters"
    return Markup('<span class="tall" tabindex="0">{}</span>').format(sight(text[:MOST])) + small(length)


def shown(value: Any) -> Markup:
    """One value.  A null isn't the word null, and an empty text isn't nothing at all."""
    return NULL if value is None else EMPTY if value == "" else boxed(text_of(value), ends)


def alike(a: str, b: str) -> int:
    """How many characters are the same at the start."""
    return next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))


def looks(value: Any) -> str:
    """What is left of a value at a glance."""
    text = "null" if value is None else text_of(value) or "empty"
    return " ".join(unicodedata.normalize("NFKC", text).split())


def changed(old: Any, new: Any) -> Markup:
    """What goes and what comes instead."""
    sight: Callable[[str], Markup]
    if looks(old) == looks(new):  # such as 5 and "5", or one more space: then say exactly what each of them is
        sight, a, b = spelled, written(old), written(new)
    elif not old or not new or max(len(text_of(old)), len(text_of(new))) <= LONG:
        return GOES.format(shown(old)) + " " + COMES.format(shown(new))
    else:
        sight, a, b = plain_sight, text_of(old), text_of(new)
    start = alike(a, b)
    end = alike(a[start:][::-1], b[start:][::-1])
    start -= len(re.findall(r"\S*\Z", a[max(0, start - 30) : start])[0])  # back to the start of the word
    end -= len(re.findall(r"\A\S*", a[len(a) - end :][:30])[0])
    before, after = a[:start], a[len(a) - end :]
    gone, comes = a[start : len(a) - end], b[start : len(b) - end]
    lead = before if len(before) <= AROUND else re.sub(r"\A\S*\s", "", before[-AROUND:])
    trail = after if len(after) <= AROUND else re.sub(r"\s\S*\Z", "", after[:AROUND])
    return Markup("").join(
        [
            small(f"{len(before) - len(lead):,} characters stay the same ") if lead != before else "",
            sight(lead),
            GOES.format(boxed(gone, sight)) + " " if gone else "",
            COMES.format(boxed(comes, sight)) if comes else "",
            sight(trail),
            small(f" {len(after) - len(trail):,} characters stay the same") if trail != after else "",
        ]
    )


def unchanged(value: Any) -> Markup:
    text = text_of(value)
    return shown(value) if len(text) <= TALL else plain_sight(text[:LONG]) + small(f"... {len(text):,} characters")


@dataclass
class Cell:
    """One value on the page.  Its kind is "open" if it isn't known until the change is applied, and "same" if it stays."""

    html: Markup
    kind: str = ""
    matters: bool = True  # columns with one of these come first

    @property
    def css(self) -> str:
        return " ".join(filter(None, (self.kind, "long" if len(self.html.striptags()) > 80 else "")))


def cell(did: str, old: Any, new: Any, name: str | None) -> Cell:
    """Name is what a value goes by that will be a different one when the change is applied."""
    differs = written(old) != written(new)
    gone = GOES.format(shown(old)) + " " if did == "changed" and differs else ""
    if name == "may differ":
        by_then = Markup("{}, or whatever it is by then").format(shown(old if did == "removed" else new))
        return Cell(gone + by_then, "open", differs)
    if name is not None:
        return Cell(gone + plain_sight(name.replace(" in public.", " in ")), "open")
    if did == "changed":
        return Cell(changed(old, new)) if differs else Cell(unchanged(new), "same", False)
    return Cell(COMES.format(shown(new)) if did == "added" else GOES.format(shown(old)), "", differs)


def by_table(rows: list[Row], named: list[Row]) -> list[dict[str, Any]]:
    """Group a change's rows for the page: each table once, with its key first and then the columns that matter.

    Named are the same rows, with names for the values that aren't known yet.
    """
    tables: dict[str, dict[str, Any]] = {}
    for r, n in zip(rows, named, strict=True):
        before, after, key = r["before"] or {}, r["after"] or {}, r["key"] or {}
        did = "added" if r["before"] is None else "removed" if r["after"] is None else "changed"
        names = n["after"] or n["before"]
        cells = {
            c: cell(did, before.get(c), after.get(c), names[c] if names[c] != value else None)
            for c, value in (after or before).items()
        }
        t = tables.setdefault(r["table"], {"name": r["table"].removeprefix("public."), "count": {}, "columns": {}, "rows": []})
        t["count"][did] = t["count"].get(did, 0) + 1
        for c in cells:
            t["columns"][c] = min(t["columns"].get(c, 2), 0 if c in key else 1 if cells[c].matters else 2)
        t["rows"].append({"did": did, "cells": cells})
    for t in tables.values():
        t["columns"] = sorted(t["columns"], key=t["columns"].get)
    return list(tables.values())
