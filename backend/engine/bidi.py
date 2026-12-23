"""
Bidirectional text: the Unicode algorithm (UAX #9), reduced to what one line of
a PDF needs, and its inverse.

A PDF knows nothing about reading direction. It draws glyphs from left to right,
so a Hebrew word sits in the file with its last letter first. Two conversions
are therefore needed, and both return *permutations* rather than strings: the
surgery has to know which glyph each character came from.

  forward   reading order -> drawing order, to write a replacement
  inverse   drawing order -> reading order, to search the page

The inverse is not unique: "ABC 12 אבג" is drawn identically for two different
readings. `to_logical` returns a reading that draws back exactly what is on the
page whenever there is one, and says so.

Left out on purpose: explicit embeddings and isolates. They are invisible
control characters, absent from drawn text, and stripped from what users paste.
"""

from __future__ import annotations

import re
import unicodedata
from typing import List, Tuple

_RTL_CHAR = re.compile("[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufeff]")

# LRM, RLM, ALM, embeddings, overrides, isolates. Text copied from a messaging
# app or a word processor is full of them, and no font draws them.
_CONTROLS = re.compile("[\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]")

_MIRROR = {}
for _a, _b in ("()", "[]", "{}", "<>", "«»", "‹›", "≤≥", "⟨⟩"):
    _MIRROR[_a], _MIRROR[_b] = _b, _a

_OPENERS = {"(": ")", "[": "]", "{": "}", "⟨": "⟩"}
_CLOSERS = set(_OPENERS.values())


def mirror(ch: str) -> str:
    return _MIRROR.get(ch, ch)


def strip_controls(text: str) -> str:
    return _CONTROLS.sub("", text)


def is_rtl(ch: str) -> bool:
    return unicodedata.bidirectional(ch) in ("R", "AL")


def has_rtl(text: str) -> bool:
    """Cheap on purpose: runs on every page of every document."""
    return any(is_rtl(m.group()) for m in _RTL_CHAR.finditer(text))


def is_cursive(text: str) -> bool:
    """Arabic, Syriac...: letters whose shape depends on their neighbours."""
    return any(unicodedata.bidirectional(c) == "AL" for c in text)


# --------------------------------------------------------------------------
# Embedding levels
# --------------------------------------------------------------------------


def _levels(text: str, rtl: bool, numbers_follow_latin: bool = True) -> List[int]:
    n = len(text)
    base = 1 if rtl else 0
    edge = "R" if rtl else "L"
    orig = [unicodedata.bidirectional(c) or "L" for c in text]
    t = list(orig)

    # W1-W3: marks take the type of their base, digits after Arabic are Arabic
    prev = strong = edge
    for i in range(n):
        if t[i] in ("NSM", "BN"):
            t[i] = prev
        prev = t[i]
        if t[i] in ("L", "R", "AL"):
            strong = t[i]
        elif t[i] == "EN" and strong == "AL":
            t[i] = "AN"
    t = ["R" if x == "AL" else x for x in t]

    # W4: one separator between two numbers belongs to the number
    for i in range(1, n - 1):
        if t[i - 1] == t[i + 1] and (
                (t[i] in ("ES", "CS") and t[i - 1] == "EN")
                or (t[i] == "CS" and t[i - 1] == "AN")):
            t[i] = t[i - 1]

    # W5-W6: currency and percent signs stick to an adjacent number
    i = 0
    while i < n:
        if t[i] != "ET":
            i += 1
            continue
        j = i
        while j < n and t[j] == "ET":
            j += 1
        if (i and t[i - 1] == "EN") or (j < n and t[j] == "EN"):
            t[i:j] = ["EN"] * (j - i)
        i = j
    t = ["ON" if x in ("ES", "ET", "CS") else x for x in t]

    # W7: a number after Latin text is part of it
    if numbers_follow_latin:
        strong = edge
        for i in range(n):
            if t[i] in ("L", "R"):
                strong = t[i]
            elif t[i] == "EN" and strong == "L":
                t[i] = "L"

    def side(x: str) -> str:
        return {"L": "L", "R": "R", "EN": "R", "AN": "R"}.get(x, "")

    # N0: both brackets of a pair take the same direction
    stack: List[Tuple[str, int]] = []
    pairs: List[Tuple[int, int]] = []
    for i, c in enumerate(text):
        if t[i] != "ON":
            continue
        if c in _OPENERS:
            stack.append((_OPENERS[c], i))
        elif c in _CLOSERS:
            for k in range(len(stack) - 1, -1, -1):
                if stack[k][0] == c:
                    pairs.append((stack[k][1], i))
                    del stack[k:]
                    break
    for a, b in sorted(pairs):
        inside = {side(x) for x in t[a + 1:b]} - {""}
        if edge in inside:
            t[a] = t[b] = edge
        elif inside:
            before = next((side(x) for x in reversed(t[:a]) if side(x)), edge)
            t[a] = t[b] = before if before in inside else edge

    # N1-N2: what is left follows its surroundings, or the line
    i = 0
    while i < n:
        if side(t[i]):
            i += 1
            continue
        j = i
        while j < n and not side(t[j]):
            j += 1
        left = side(t[i - 1]) if i else edge
        right = side(t[j]) if j < n else edge
        t[i:j] = [left if left == right else edge] * (j - i)
        i = j

    if rtl:
        lv = [1 if x == "R" else 2 for x in t]
    else:
        lv = [{"L": 0, "R": 1}.get(x, 2) for x in t]

    # L1: blanks at the end of the line go with the line
    i = n - 1
    while i >= 0 and orig[i] in ("WS", "S", "B", "BN"):
        lv[i] = base
        i -= 1
    return lv


def _reorder(levels: List[int]) -> List[int]:
    """L2: position on the line -> index in the text."""
    order = list(range(len(levels)))
    for lv in range(max(levels, default=0), 0, -1):
        i = 0
        while i < len(order):
            if levels[order[i]] < lv:
                i += 1
                continue
            j = i
            while j < len(order) and levels[order[j]] >= lv:
                j += 1
            order[i:j] = order[i:j][::-1]
            i = j
    return order


# --------------------------------------------------------------------------
# The two conversions
# --------------------------------------------------------------------------


def to_visual(text: str, rtl: bool, numbers_follow_latin: bool = True
              ) -> Tuple[str, List[int]]:
    """
    Reading order -> drawing order. Returns (drawn text, permutation), where
    permutation[k] is the index in `text` of the k-th glyph from the left.
    """
    lv = _levels(text, rtl, numbers_follow_latin)
    order = _reorder(lv)
    return "".join(mirror(text[i]) if lv[i] & 1 else text[i] for i in order), order


def to_logical(drawn: str, rtl: bool) -> Tuple[str, List[int], bool]:
    """
    Drawing order -> reading order. Returns (text, permutation, exact), where
    permutation[k] is the position on the line of the k-th character read, and
    `exact` says that the text draws back precisely what is on the page.
    """
    first = None
    # Reordering is close to being its own inverse: the runs to flip are the
    # same in both directions. The second attempt covers a number drawn to the
    # right of a Latin word it does not belong to.
    for follow in (True, False):
        text, order = to_visual(drawn, rtl, follow)
        if to_visual(text, rtl)[0] == drawn:
            return text, order, True
        first = first or (text, order)
    return first[0], first[1], False
