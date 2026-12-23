"""
Rewriting a line as a whole: Hebrew, and lines made of separate pieces.

surgery.py edits a string where it stands and lets the text cursor carry what
follows. That fails in two situations, which are handled here.

**The line is cut into pieces**, each with a position of its own: one per font,
per word, or per letter, depending on the producer. Nothing carries what follows
then, and a longer text would be drawn over it.

**The line contains right-to-left text**, or is about to:

1. *Order.* The stream holds what is drawn, from left to right, so words are
   stored backwards. Some producers do write in reading order, but by moving
   the cursor back after every letter. Only geometry tells: lines are rebuilt
   here from where glyphs really are, never from the order of the stream. The
   result is a `View`, the text of the unit as a person reads it, and every
   search runs on it.
2. *Direction of growth.* The line hangs from its right edge. A longer word
   pushes what follows *to the left*, and an isolated cell grows to the left.
3. *Fonts.* Digits, punctuation and even spaces often come from another font
   than the letters. Adding "4 " in front of a Hebrew word means borrowing the
   digit from the font that already draws digits on that line.

The writer places every glyph of the line explicitly: a piece of text that must
not move gets its original position back, whatever was written before it. It
does not matter, then, whether the producer cut the line into one string, sixty
positioned fragments, or letters walking backwards.

All the replacements of a line go through the same door, this one or
surgery.py: `write_line` redraws from the original stream and would lose an edit
made elsewhere.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import pikepdf

from .bidi import (has_rtl, is_cursive, is_rtl, strip_controls, to_logical,
                   to_visual)

# Two pieces belong to the same line when the blank between them, in ems, is
# within these bounds. Same values as the joining of positioned glyphs.
_JOIN_MIN, _JOIN_MAX = -0.15, 0.7
# Pieces drawn by the same instruction are allowed the blanks of justified text.
_JOIN_SAME_INSTR = 2.5
# Above this, the blank reads as a space.
_SPACE_EM = 0.18
# Width given to a space that no font can draw, on a line with no other blank.
_BLANK_EM = 0.25
# Exponents, indices, footnote marks: smaller than the text, off its baseline by
# at most this, and this close to what they go with (in ems).
_RAISED_SIZE, _RAISED_EM, _RAISED_GAP = 0.85, 0.6, 0.3
# What letters cover above and below their baseline, in ems.
_INK_TOP, _INK_BOTTOM = 0.7, 0.2
# Below this (text units), a displacement is rounding noise.
_EPS = 1e-4

# Accents that TeX draws on their own, on top of a letter: the letter comes next
# in the stream, and starts before the accent ends.
_ACCENTS = frozenset("´`¨ˆ˜¸˘ˇ˙˚¯˝^~")

SCATTERED = "the letters of this line are not drawn next to each other"


# --------------------------------------------------------------------------
# Lines
# --------------------------------------------------------------------------


@dataclass
class Cell:
    """One character of a line, where it is drawn."""

    char: str
    phys: Optional[int]        # index in unit.text, None = blank with no glyph
    op: int = -1
    code: int = -1
    x0: float = 0.0            # along the baseline, in user space
    x1: float = 0.0


@dataclass
class Line:
    start: int                 # offset in the text of the view
    text: str                  # in reading order
    cells: List[Cell]          # from left to right
    order: List[int]           # reading rank -> position in `cells`
    rtl: bool = False          # the line hangs from its right edge
    mixed: bool = False        # rebuilt here: contains right-to-left text
    exact: bool = True         # drawing `text` gives back `cells`
    # Frame of the baseline in user space, to turn an abscissa into a point.
    axis: Tuple[float, float] = (1.0, 0.0)
    offset: float = 0.0

    def ranks(self) -> List[int]:
        """Position on the line -> reading rank, the inverse of `order`."""
        out = [0] * len(self.order)
        for rank, pos in enumerate(self.order):
            out[pos] = rank
        return out


@dataclass
class View:
    """The text of a unit in reading order, and the way back to the stream."""

    text: str
    lines: List[Line] = field(default_factory=list)     # empty = `text` as is

    def locate(self, start: int, end: int) -> List[Tuple[Line, int, int]]:
        """[(line, start, end)] in line coordinates, for a range of the text."""
        out = []
        i = max(0, bisect_right([l.start for l in self.lines], start) - 1)
        for line in self.lines[i:]:
            if line.start >= end:
                break
            a, b = max(0, start - line.start), min(len(line.text), end - line.start)
            if a < b:
                out.append((line, a, b))
        return out

    def indices(self, start: int, end: int) -> List[int]:
        """Positions in unit.text of a range of the view."""
        if not self.lines:
            return list(range(start, end))
        return [line.cells[line.order[i]].phys
                for line, a, b in self.locate(start, end) for i in range(a, b)
                if line.cells[line.order[i]].phys is not None]

    def segments(self, start: int, end: int) -> List[Tuple[int, int, int, int]]:
        """[(line start, line end, start, end)] in the text, for a range of it."""
        out = []
        pos = self.text.rfind("\n", 0, start) + 1
        while pos < end:
            stop = self.text.find("\n", pos)
            stop = len(self.text) if stop < 0 else stop
            a, b = max(start, pos), min(end, stop)
            if a < b:
                out.append((pos, stop, a, b))
            pos = stop + 1
        return out

    def plain_range(self, start: int, end: int) -> Optional[Tuple[int, int]]:
        """The same range in unit.text, None if reading order differs there."""
        if not self.lines:
            return start, end
        pieces = self.locate(start, end)
        if not pieces or any(line.mixed for line, _a, _b in pieces):
            return None
        first = pieces[0][0].cells[pieces[0][1]].phys
        last = pieces[-1][0].cells[pieces[-1][2] - 1].phys + 1
        return (first, last) if last - first == end - start else None


@dataclass
class _Atom:
    """The characters one operator draws, as a block."""

    op: int
    first: int                 # range in unit.text
    last: int
    x0: float = 0.0
    x1: float = 0.0
    perp: float = 0.0
    em: float = 0.0
    axis: Optional[Tuple[float, float]] = None     # None = leave it alone
    line: Optional[int] = None


def _atoms(unit, first: int = 0, last: Optional[int] = None) -> List[_Atom]:
    out: List[_Atom] = []
    for i, ref in enumerate(unit.char_refs[first:last], first):
        if ref is None:
            continue
        if out and out[-1].op == ref.op_index:
            out[-1].last = i + 1
        else:
            out.append(_Atom(ref.op_index, i, i + 1))
    for a in out:
        _place(unit, a)
    return out


def _place(unit, a: _Atom) -> _Atom:
    op = unit.ops[a.op]
    m = op.matrix
    k = (m[0] ** 2 + m[1] ** 2) ** 0.5
    # A mirrored matrix walks to the left on its own (some OCR layers do it):
    # the string is then already in reading order.
    if k < 1e-8 or op.fsize <= 0 or op.th <= 0 or m[0] * m[3] - m[1] * m[2] <= 0:
        return a
    ux, uy = m[0] / k, m[1] / k
    a.axis = (ux, uy)
    a.x0 = m[4] * ux + m[5] * uy
    a.x1 = a.x0 + op.total_advance() * k
    a.perp = m[5] * ux - m[4] * uy
    a.em = op.fsize * k
    return a


def _chains(unit, atoms: List[_Atom]) -> List[List[_Atom]]:
    """Groups the blocks that sit side by side on one baseline, left to right."""
    chains: List[List[_Atom]] = []
    placed = [a for a in atoms if a.axis]
    placed.sort(key=lambda a: (round(a.axis[0], 3), round(a.axis[1], 3), a.perp))

    i = 0
    while i < len(placed):
        j = i + 1
        while j < len(placed) \
                and abs(placed[j].axis[0] - placed[i].axis[0]) < 2e-3 \
                and abs(placed[j].axis[1] - placed[i].axis[1]) < 2e-3 \
                and placed[j].perp - placed[j - 1].perp < max(0.1, placed[j].em * 0.04):
            j += 1
        open_: List[List[_Atom]] = []
        for a in sorted(placed[i:j], key=lambda a: (a.x0, a.x1)):
            best = None
            for chain in open_:
                end = chain[-1]
                same = unit.ops[end.op].instr == unit.ops[a.op].instr
                gap = (a.x0 - end.x1) / a.em
                if _JOIN_MIN <= gap <= (_JOIN_SAME_INSTR if same else _JOIN_MAX) \
                        and (best is None or abs(gap) < best[0]):
                    best = (abs(gap), chain)
            if best:
                best[1].append(a)
            else:
                open_.append([a])
        chains.extend(open_)
        i = j
    return chains


def _cells(unit, chain: List[_Atom], as_stored: bool = False) -> List[Cell]:
    """`as_stored`: blanks between blocks come from unit.text, not from geometry."""
    out: List[Cell] = []
    for n, a in enumerate(chain):
        op = unit.ops[a.op]
        k = (a.x1 - a.x0) / (op.total_advance() or 1.0)
        if as_stored:
            blank = n > 0 and unit.text[chain[n - 1].last:a.first] == " "
        else:
            blank = bool(out) and (a.x0 - out[-1].x1) > a.em * _SPACE_EM \
                and not out[-1].char.isspace() and not unit.text[a.first].isspace()
        if blank:
            out.append(Cell(" ", None, x0=out[-1].x1, x1=a.x0))
        edges = [0.0]
        for i in range(len(op.codes)):
            edges.append(edges[-1] + op.code_advance(i))
        i = a.first
        while i < a.last:
            code = unit.char_refs[i].code_index
            j = i
            while j < a.last and unit.char_refs[j].code_index == code:
                j += 1
            # One glyph standing for several letters lists them as they are read
            group = list(range(i, j))
            if j - i > 1 and is_rtl(unit.text[i]):
                group.reverse()
            for p in group:
                out.append(Cell(unit.text[p], p, a.op, code,
                                a.x0 + edges[code] * k, a.x0 + edges[code + 1] * k))
            i = j
    return out


def _letters(text: str) -> Tuple[int, int]:
    rtl = sum(1 for c in text if is_rtl(c))
    return rtl, sum(1 for c in text if c.isalpha()) - rtl


def _reads_rtl(drawn: str, page_rtl: bool) -> bool:
    """
    Direction of a line holding both scripts, from what is drawn. Mostly Hebrew
    is Hebrew. Otherwise the page decides, "name@example.com :דוא״ל" being a
    Hebrew line on a Hebrew invoice, except for Hebrew words enclosed in Latin
    text, which are a quotation.
    """
    r, l = _letters(drawn)
    if r >= l:
        return True
    strong = [is_rtl(c) for c in drawn if c.isalpha()]
    return page_rtl and (strong[0] or strong[-1])


def _solid(unit, atoms: List[_Atom]) -> List[_Atom]:
    """Without the accents drawn on their own, unless there is nothing else."""
    return [a for a in atoms if unit.text[a.first:a.last] not in _ACCENTS] or atoms


def _settle(unit, start: int, parts: Sequence[Tuple[int, int]]) -> Optional[Line]:
    """
    A line whose text is kept as it is in the stream, the ranges `parts` of
    unit.text, but with the position of its glyphs. None if they do not follow
    one another.
    """
    atoms = [a for first, last in parts for a in _atoms(unit, first, last)]
    if not atoms or any(a.axis is None for a in atoms):
        return None
    solid = _solid(unit, atoms)
    for a, b in zip(solid, solid[1:]):
        if b.x0 < a.x0 or abs(b.perp - a.perp) > max(0.1, a.em * 0.04):
            return None
    cells = _cells(unit, atoms, as_stored=True)
    text = "".join(c.char for c in cells)
    if text != "".join(unit.text[first:last] for first, last in parts):
        return None
    return Line(start=start, text=text, cells=cells, order=list(range(len(cells))),
                exact=False, axis=atoms[0].axis, offset=atoms[0].perp)


def build_view(unit) -> View:
    if not has_rtl(unit.text):
        return View(unit.text)

    atoms = _atoms(unit)
    chains = [c for c in _chains(unit, atoms)
              if any(has_rtl(unit.text[a.first:a.last]) for a in c)]
    for n, chain in enumerate(chains):
        for a in chain:
            a.line = n

    page_rtl, page_ltr = _letters(unit.text)
    rights = [c[-1].x1 for c in chains]

    text: List[str] = []
    lines: List[Line] = []
    size = 0

    def add(line: Line) -> None:
        nonlocal size
        if lines:
            text.append("\n")
            size += 1
        line.start = size
        lines.append(line)
        text.append(line.text)
        size += len(line.text)

    def add_plain(first: int, last: int) -> None:
        """Untouched text keeps its own segmentation, character for character."""
        line = _settle(unit, 0, [(first, last)]) if page_rtl > page_ltr else None
        # A date or a phone number under Hebrew lines, flush with their right
        # edge, hangs from that edge too.
        if line and any(abs(line.cells[-1].x1 - x) < 1.0 for x in rights):
            line.rtl = line.mixed = True
        else:
            line = Line(start=0, text=unit.text[first:last],
                        cells=[Cell(unit.text[i], i) for i in range(first, last)],
                        order=list(range(last - first)))
        add(line)

    done = set()
    k = 0
    while k < len(atoms):
        a = atoms[k]
        if a.line is None:
            j = k
            while j + 1 < len(atoms) and atoms[j + 1].line is None:
                j += 1
            pos = a.first
            for part in unit.text[a.first:atoms[j].last].split("\n"):
                if part:
                    add_plain(pos, pos + len(part))
                pos += len(part) + 1
            k = j + 1
            continue
        k += 1
        if a.line in done:
            continue
        done.add(a.line)
        chain = chains[a.line]
        cells = _cells(unit, chain)
        drawn = "".join(c.char for c in cells)
        rtl = _reads_rtl(drawn, page_rtl > page_ltr)
        read, order, exact = to_logical(drawn, rtl)
        add(Line(start=0, text=read, cells=cells, order=order, rtl=rtl, mixed=True,
                 exact=exact, axis=chain[0].axis, offset=chain[0].perp))
    return View("".join(text), lines)


def row_of(unit, first: int, last: int) -> List[Tuple[int, int]]:
    """
    The pieces of unit.text that share a line with unit.text[first:last].

    An exponent or a symbol cuts the text: in "the former[1]. Next", the full
    stop starts a new piece, and must still follow when "former" gets longer.
    """
    if unit.view.lines:
        return [(first, last)]        # rebuilt from geometry already
    if unit.rows is None:
        unit.rows = _rows(unit)
    return unit.rows.get(first, [(first, last)])


def _rows(unit) -> Dict[int, List[Tuple[int, int]]]:
    out: Dict[int, List[Tuple[int, int]]] = {}
    recent: List[Tuple[_Atom, List[Tuple[int, int]]]] = []     # (last block, pieces)
    pos = 0
    for part in unit.text.split("\n"):
        first, last = pos, pos + len(part)
        pos = last + 1
        atoms = _atoms(unit, first, last)
        if not atoms or any(a.axis is None for a in atoms):
            continue
        head, tail = atoms[0], max(_solid(unit, atoms), key=lambda a: a.x1)
        row = [(first, last)]
        for n in range(len(recent) - 1, -1, -1):
            end, pieces = recent[n]
            if abs(end.axis[0] - head.axis[0]) + abs(end.axis[1] - head.axis[1]) < 1e-3 \
                    and abs(end.perp - head.perp) < max(0.1, end.em * 0.04) \
                    and _JOIN_MIN * end.em <= head.x0 - _reach(unit, end, head.x0) \
                    < _JOIN_MAX * end.em:
                pieces.append(row[0])
                row = pieces
                del recent[n]
                break
        out[first] = row
        recent = recent[-11:] + [(tail, row)]
    return out


def _reach(unit, end: _Atom, until: float) -> float:
    """How far a line goes past its last block, thanks to what is attached to it."""
    edge = end.x1
    for a, limit in sorted(_neighbours(unit, end.axis, end.perp, end.em),
                           key=lambda n: n[0].x0):
        if a.x0 >= until:
            break
        if a.x0 >= end.x1 + _JOIN_MIN * end.em and a.x0 - edge < limit * end.em:
            edge = max(edge, a.x1)
    return edge


def in_pieces(unit, first: int, last: int, stop: int) -> Optional[bool]:
    """
    Is what follows unit.text[first:last], up to the end of the line at `stop`,
    placed on its own, out of reach of the cursor? None if nothing follows.
    """
    ops = lambda a, b: (unit.ops[r.op_index] for r in unit.char_refs[a:b]
                        if r is not None)
    after = {op.run for op in ops(last, stop)}
    if not after:
        return None
    head = next(ops(first, last), None)
    return head is not None and after != {head.run}


def has_attached(unit, last: int, stop: int) -> bool:
    """Does unit.text[last:stop], or what precedes it, carry exponents or symbols?"""
    atoms = [a for a in _atoms(unit, last - 1, stop) if a.axis]
    ref = unit.char_refs[last - 1]
    if not atoms or ref is None:
        return False
    head = atoms[0]
    op = unit.ops[head.op]
    lo = head.x0 + op.offset_at(ref.code_index + 1) * unit_length(op)
    hi = max(a.x1 for a in atoms)
    return any(lo + _JOIN_MIN * head.em <= a.x0 <= hi + limit * head.em for a, limit
               in _neighbours(unit, head.axis, head.perp, head.em))


# --------------------------------------------------------------------------
# From a match to a piece of line
# --------------------------------------------------------------------------


@dataclass
class LineEdit:
    """What becomes of one line: the cells [lo, hi) are redrawn as `text`."""

    line: Line
    lo: int
    hi: int
    text: str                         # from left to right
    em: float = 1.0
    # Set by the document layer, which alone knows the page.
    gap: Optional[float] = None
    room: Optional[float] = None
    # Set by the planning.
    aligned: bool = False
    x: float = 0.0                    # left edge of the new block
    width: float = 0.0
    scale: float = 1.0
    blank: float = _BLANK_EM          # width of a space no font can draw, in ems
    push: float = 0.0                 # displacement of what follows
    carried: float = 0.0              # displacement due to the rest of the line
    # What a longer text pushes away, see _find_tail.
    followers: range = range(0)
    attached: List[_Atom] = field(default_factory=list)
    runs: List[tuple] = field(default_factory=list)
    repairs: List[tuple] = field(default_factory=list)   # (font, missing character)

    @property
    def x0(self) -> float:
        return min(c.x0 for c in self.line.cells[self.lo:self.hi])

    @property
    def x1(self) -> float:
        return max(c.x1 for c in self.line.cells[self.lo:self.hi])

    @property
    def tail(self) -> Optional[Tuple[float, float]]:
        """Part of the baseline that a longer text pushes away."""
        spans = [(c.x0, c.x1) for c in (self.line.cells[i] for i in self.followers)]
        spans += [(a.x0, a.x1) for a in self.attached]
        if not spans:
            return None
        return min(s[0] for s in spans), max(s[1] for s in spans)

    @property
    def extent(self) -> Tuple[float, float]:
        """Part of the baseline that is expected to change."""
        lo, hi = min(self.x0, self.x), max(self.x1, self.x + self.width)
        if self.push and self.tail:
            lo = min(lo, self.tail[0] + min(0.0, self.push))
            hi = max(hi, self.tail[1] + max(0.0, self.push))
        return lo + min(0.0, self.carried), hi + max(0.0, self.carried)


def _edit_line(line: Line, a: int, b: int, target: str) -> LineEdit:
    """
    Which cells to redraw so that the characters [a, b) read `target`.

    Usually those very cells. But characters that follow each other when read
    are not always neighbours on the page, and new text can change the side its
    surroundings fall on. The range is then widened until the rest of the line
    really is left alone.
    """
    n = len(line.text)
    where = line.ranks()
    lo, hi = a, b
    while True:
        spots = [line.order[i] for i in range(lo, hi)]
        left, right = min(spots), max(spots) + 1
        inside = where[left:right]
        lo, hi = min(inside), max(inside) + 1
        if hi - lo != right - left:
            continue

        piece = line.text[lo:a] + target + line.text[b:hi]
        size = len(piece)
        if not line.exact:
            # No reading draws this line back, or its text was kept as drawn:
            # only the piece can be put in order. Without a right-to-left letter
            # around, what is typed is what gets drawn.
            r, l = _letters(piece if hi - lo == n else line.text + piece)
            rtl = bool(r) and (line.rtl or (hi - lo == n and r >= l))
            return LineEdit(line, left, right, to_visual(piece, rtl)[0])

        drawn, order = to_visual(line.text[:lo] + piece + line.text[hi:], line.rtl)
        kept = [i if i < lo else i - size + hi - lo
                for i in order if not lo <= i < lo + size]
        if kept == where[:left] + where[right:] \
                and all(lo <= i < lo + size for i in order[left:left + size]):
            return LineEdit(line, left, right, drawn[left:left + size])
        lo, hi = max(0, lo - 1), min(n, hi + 1)


def _share_out(pieces: Sequence[Tuple[Line, int, int]], target: str
               ) -> Optional[List[str]]:
    """Splits a replacement between the lines its source is spread over."""
    if "\n" in target:
        parts = [p.strip() for p in target.splitlines()]
        if len(parts) < len(pieces):
            return None
        return parts[:len(pieces) - 1] + [", ".join(parts[len(pieces) - 1:])]
    words = target.split()
    parts = []
    for line, a, b in pieces[:-1]:
        n = len(line.text[a:b].split())
        parts.append(" ".join(words[:n]))
        words = words[n:]
    parts.append(" ".join(words))
    return parts if all(parts) else None


def make_edits(unit, start: int, end: int, target: str
               ) -> Tuple[List[LineEdit], Optional[str]]:
    """(one edit per line touched, reason for giving up) for a range of the view."""
    view: View = unit.view
    target = strip_controls(target)
    pieces = []
    for first, last, a, b in view.segments(start, end):
        line = view.locate(first, last)[0][0] if view.lines else None
        shift = -first
        if line is None or not line.mixed:
            at = line.cells[0].phys if line else first
            own = [(at, at + last - first)]
            row = row_of(unit, *own[0])
            line = _settle(unit, row[0][0] if len(row) > 1 else first, row)
            if line is not None:
                shift += sum(q - p for p, q in row if p < at)
            else:
                line = _settle(unit, first, own)
            if line is None:
                return [], SCATTERED
        pieces.append((line, a + shift, b + shift))
    if not pieces:
        return [], "no real character in the span"

    if len(pieces) == 1:
        parts = [", ".join(target.splitlines())] if "\n" in target else [target]
    else:
        parts = _share_out(pieces, target)
    if parts is None or not all(parts):
        return [], ("the source is spread over %d lines, the replacement does not "
                    "have enough words to fill them" % len(pieces))
    edits = [_edit_line(line, a, b, part)
             for (line, a, b), part in zip(pieces, parts)]
    for e in edits:
        real = next((c for c in e.line.cells[e.lo:e.hi] if c.phys is not None), None)
        if real is None:
            return [], "no real character in the span"
        host = unit.ops[real.op]
        e.em = host.fsize * unit_length(host)
        _find_tail(unit, e)
    return edits, None


def _find_tail(unit, e: LineEdit) -> None:
    """
    What follows a replacement on its line and has to move along: the text, up
    to the first wide blank, and what is attached to it.
    """
    cells, rtl = e.line.cells, e.line.rtl
    beyond = range(e.lo - 1, -1, -1) if rtl else range(e.hi, len(cells))
    # Distances are counted away from the replacement, whatever the direction.
    away = (lambda x0, x1: (-x1, -x0)) if rtl else (lambda x0, x1: (x0, x1))
    start = edge = away(e.x0, e.x1)[1]
    items = [away(cells[i].x0, cells[i].x1) + (_JOIN_SAME_INSTR, i, None) for i in beyond]
    items += [away(a.x0, a.x1) + (limit, -1, a) for a, limit
              in _neighbours(unit, e.line.axis, e.line.offset, e.em)]
    e.attached, last = [], None
    for near, far, limit, i, atom in sorted(items, key=lambda t: t[:2]):
        if near < start + _JOIN_MIN * e.em and atom is not None:
            continue
        if near - edge >= limit * e.em:
            if atom is None:
                break
            continue
        edge = max(edge, far)
        if atom is None:
            last = i if last is None else min(last, i) if rtl else max(last, i)
        else:
            e.attached.append(atom)
    if last is None:
        e.followers = range(0)
    else:
        e.followers = range(last, e.lo) if rtl else range(e.hi, last + 1)


def _neighbours(unit, axis, offset: float, em: float) -> List[Tuple[_Atom, float]]:
    """
    Pieces around a baseline that are no part of its text, with how close to it
    they must be to belong there: exponents and indices, and symbols whose font
    does not say which letters they are, frequent in formulas.
    """
    out = []
    for a in _around(unit, axis, offset, _RAISED_EM * em):
        if abs(a.perp - offset) > max(0.1, em * 0.04):
            if a.em < _RAISED_SIZE * em:
                out.append((a, _RAISED_GAP))
        elif not unit.ops[a.op].text:
            out.append((a, _JOIN_MAX))
    return out


def _around(unit, axis, offset: float, reach: float):
    """The blocks of the unit whose baseline is within `reach` of this one."""
    if unit.atoms is None:
        placed = (_place(unit, _Atom(i, 0, 0)) for i in range(len(unit.ops)))
        unit.atoms = sorted((a for a in placed if a.axis), key=lambda a: a.perp)
    first = bisect_left(unit.atoms, offset - reach, key=lambda a: a.perp)
    for a in unit.atoms[first:]:
        if a.perp > offset + reach:
            break
        if abs(a.axis[0] - axis[0]) + abs(a.axis[1] - axis[1]) < 1e-3:
            yield a


def clearance(unit, axis, offset: float, em: float, edge: float,
              rtl: bool = False) -> Optional[float]:
    """
    Distance from the abscissa `edge` to the next text a longer line would hit,
    None if there is none. Two columns are seldom level: what matters is that
    the letters would touch, not that the lines match.
    """
    best = None
    for a in _around(unit, axis, offset, 2.5 * em):
        text = unit.ops[a.op].text
        if text and not text.strip():
            continue
        shared = min(offset + _INK_TOP * em, a.perp + _INK_TOP * a.em) \
            - max(offset - _INK_BOTTOM * em, a.perp - _INK_BOTTOM * a.em)
        if shared <= 0.15 * min(em, a.em):
            continue
        gap = edge - a.x1 if rtl else a.x0 - edge
        if gap >= -0.05 * em and (best is None or gap < best):
            best = gap
    return None if best is None else max(0.0, best)


def gap_after(unit, first: int, last: int) -> Optional[float]:
    """The same, past the end of unit.text[first:last]."""
    atoms = [a for a in _atoms(unit, first, last) if a.axis]
    if not atoms:
        return None
    end = max(atoms, key=lambda a: a.x1)
    return clearance(unit, end.axis, end.perp, end.em, end.x1)


# --------------------------------------------------------------------------
# Fonts
# --------------------------------------------------------------------------

_STYLE = re.compile(r"(bold|black|heavy|semi|demi|light|thin|medium|italic|oblique)", re.I)
_WORD = re.compile("\\s+|[^\\s\u0590-\u05ff\ufb1d-\ufb4f]+|[\u0590-\u05ff\ufb1d-\ufb4f]+")


def _style(font) -> frozenset:
    return frozenset(m.lower().replace("oblique", "italic")
                     for m in _STYLE.findall(font.display_name))


def _script(text: str) -> str:
    return "R" if has_rtl(text) else "N"


def _drawable(font, text: str) -> bool:
    return font.editable and font.coverage_of_text(text)[0] in (
        "certain", "program", "declare")


def _candidates(unit, edit: LineEdit) -> List[Tuple[object, str, bool]]:
    """
    Fonts already on the page that can take part in the new text, best first:
    those of the replaced text, then of the line, then of the page. Each comes
    with the script it draws there and with whether it belongs to the line.

    Borrowing is for right-to-left lines, where fonts share the work by script.
    Elsewhere another font is another design: the missing glyph is better taken
    from the original font, by the repair.
    """
    cells = edit.line.cells
    own = dict.fromkeys(c.op for c in cells[edit.lo:edit.hi] if c.phys is not None)
    near = dict.fromkeys(c.op for c in cells if c.phys is not None)
    host = unit.ops[next(iter(own))]
    style = _style(host.font)
    share = has_rtl(edit.text) or has_rtl(edit.line.text)
    out, seen = [], set()
    for i in list(own) + list(near) + _palette(unit):
        op = unit.ops[i]
        key = (op.font_key, _script(op.text))
        if key in seen or not op.text.strip():
            continue
        # Switching fonts means switching back: both need a resource name.
        if op.font is not host.font and (
                op.font_key is None or host.font_key is None
                or (i not in own and _style(op.font) != style)
                or (not share and op.font.display_name != host.font.display_name)):
            continue
        seen.add(key)
        out.append((op, key[1], i in near))
    return out


def _palette(unit) -> List[int]:
    """First operator using each font of the unit, for each script."""
    if unit.palette is None:
        first: Dict[tuple, int] = {}
        for i, op in enumerate(unit.ops):
            if op.text.strip():
                first.setdefault((op.font_key, _script(op.text)), i)
        unit.palette = list(first.values())
    return unit.palette


def _choose_fonts(unit, edit: LineEdit, host) -> None:
    """
    Cuts the text into `runs`, [(operator lending its font, text)]; a None
    operator stands for a blank that no font can draw. What cannot be drawn at
    all goes to `repairs`, with the font it would best be added to.
    """
    fonts = _candidates(unit, edit)
    edit.runs, edit.repairs = [], []
    out = edit.runs

    def add(op, text: str) -> None:
        if out and op is not None and out[-1][0] is not None \
                and out[-1][0].font is op.font:
            out[-1] = (out[-1][0], out[-1][1] + text)
        else:
            out.append((op, text))

    def pick(text: str):
        """On the line, the font drawing this script; then any; then the page."""
        good = [f for f in fonts if _drawable(f[0].font, text)]
        good.sort(key=lambda f: (not f[2], f[1] != _script(text)))
        return good[0][0] if good else None

    # Whole words first: a number with half its digits from another font shows.
    for word in _WORD.findall(edit.text):
        op = None
        if word.isspace() and out and out[-1][0] is not None \
                and _drawable(out[-1][0].font, word):
            op = out[-1][0]
        op = op or pick(word)
        if op is not None or word.isspace():
            add(op, word)
            continue
        for ch in word:
            op = pick(ch)
            if op is None:
                home = [f[0] for f in fonts if f[1] == _script(ch)
                        and f[0].font.font_file_key == "FontFile2"]
                op = home[0] if home else host
                edit.repairs.append((op.font, ch))
            add(op, ch)


def _usual_blank(line: Line, em: float) -> float:
    """Width of the blanks the line itself makes without a space glyph, in ems."""
    widths = sorted((c.x1 - c.x0) / em for c in line.cells if c.phys is None)
    return min(widths[len(widths) // 2], 0.5) if widths else _BLANK_EM


def _advance(op, text: str, host) -> float:
    """Advance of a text in the font of `op`, in the state of `host`."""
    font = op.font
    w = font.width_of_text(text)
    if w is None:
        w = font.width_of_text_estimated(text)
    w = w / 1000.0 * host.fsize + len(text) * host.tc
    if font.code_len == 1:
        w += text.count(" ") * host.tw
    return w * host.th / 100.0


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------


def fits_in_place(unit, edit: LineEdit) -> bool:
    """Same number of glyphs, same widths: every code is swapped where it is."""
    cells = edit.line.cells[edit.lo:edit.hi]
    if len(cells) != len(edit.text):
        return False
    for cell, ch in zip(cells, edit.text):
        if cell.phys is None:
            if ch != " ":
                return False
            continue
        op = unit.ops[cell.op]
        if len(op.texts[cell.code]) != 1:
            return False
        if ch == cell.char:
            continue
        if has_rtl(ch) != has_rtl(cell.char) or not _drawable(op.font, ch):
            return False
        old = op.font.width_of_code(op.codes[cell.code])
        if abs(op.font.width_of_text(ch) - old) / 1000.0 * edit.em > 0.01:
            return False
    return True


def _measure(unit, e: LineEdit) -> float:
    """Chooses the fonts of a new text. Returns its natural width."""
    host = unit.ops[next(c.op for c in e.line.cells[e.lo:e.hi] if c.phys is not None)]
    _choose_fonts(unit, e, host)
    e.blank = _usual_blank(e.line, e.em)
    return sum(e.blank * e.em * len(text) if op is None
               else unit_length(host) * _advance(op, text, host) for op, text in e.runs)


def share_room(unit, edits: Sequence[LineEdit]) -> None:
    """
    Splits the margin of a line between its replacements: what the shorter ones
    free, then first come, first served. An equal split would condense them all
    where most of them fit.
    """
    growing, freed = [], 0.0
    for e in edits:
        delta = 0.0 if fits_in_place(unit, e) else _measure(unit, e) - (e.x1 - e.x0)
        if delta > 0:
            growing.append((e, delta))
        elif e.tail:
            freed -= delta
    if len(growing) + (freed > 0) < 2:
        return
    left = min((e.room or 0.0) for e, _d in growing) + freed
    growing.sort(key=lambda g: g[0].lo, reverse=edits[0].line.rtl)
    for e, delta in growing:
        e.room = left
        if e.gap is not None and not e.tail:
            # The blank at the end of the line shrinks with every push before it
            e.gap = min(e.gap, left + 0.35 * e.em)
        if delta <= left:
            left -= delta


def plan(unit, rep, res, decide) -> None:
    """
    Fills `res` for a replacement made here and settles where each new block
    goes. `decide` is the width policy shared with the other lines.
    """
    from .surgery import ALIGNE, EXACT, FIT, PUSH, REGROUPE

    edits: List[LineEdit] = rep.edits
    if rep.refusal:
        res.reason = rep.refusal
        return
    if any(is_cursive(e.text) for e in edits):
        res.reason = ("Arabic-type script: the shape of a letter depends on its "
                      "neighbours, rewriting it is not supported")
        return

    fonts, levels = set(), set()
    decisions = []
    old_total = new_total = 0.0
    res.invisible_text = True

    for e in edits:
        real = [c for c in e.line.cells[e.lo:e.hi] if c.phys is not None]
        if not real:
            res.reason = "no real character in the span"
            return
        host = unit.ops[real[0].op]
        codes = {(c.op, c.code) for c in real}
        if any((c.op, c.code) in codes for c in
               e.line.cells[:e.lo] + e.line.cells[e.hi:] if c.phys is not None):
            res.reason = "the span crosses an indivisible ligature"
            return
        for c in real:
            font = unit.ops[c.op].font
            fonts.add(font.display_name)
            if not font.editable:
                res.reason = font.not_editable_reason or "font not editable"
                return
            res.invisible_text &= unit.ops[c.op].tmode == 3

        old = e.x1 - e.x0
        old_total += old
        e.aligned = fits_in_place(unit, e)
        e.scale, e.push = 1.0, 0.0
        if e.aligned:
            e.x, e.width = e.x0, old
            new_total += old
            decisions.append((0.0, EXACT, "in-place replacement", None))
            continue

        new = _measure(unit, e)
        res.repairs += e.repairs
        for op, text in e.runs:
            if op is not None and not e.repairs:
                levels.add(op.font.coverage_of_text(text)[0])
                fonts.add(op.font.display_name)
        new_total += new
        delta = new - old
        ratio = old / new if new > 1e-6 else None

        mode, why = rep.fit, ""
        if mode not in (EXACT, FIT, PUSH):
            mode, why = decide(delta, ratio, e.gap, e.room, e.em)
        if mode == FIT and ratio is None:
            mode, why = EXACT, "fit impossible (degenerate graphics state)"
        why = why or {EXACT: "compensation forced", FIT: "fit forced",
                      PUSH: "natural flow forced"}[mode]

        e.width = new
        if mode == FIT:
            e.x, e.width, e.scale = e.x0, old, ratio
        elif mode == PUSH:
            e.x = e.x1 - new if e.line.rtl else e.x0
            e.push = -delta if e.line.rtl else delta
        else:
            e.x = {"right": e.x1 - new, "center": (e.x0 + e.x1 - new) / 2.0
                   }.get(rep.anchor, e.x0)
        decisions.append((delta, mode, why, e.scale if mode == FIT else None))

    res.font_names = sorted(fonts)
    res.width_old, res.width_new = round(old_total, 3), round(new_total, 3)
    res.width_delta = round(new_total - old_total, 3)
    delta, res.fit_used, res.fit_reason, _s = max(decisions, key=lambda d: abs(d[0]))
    scales = [d[3] for d in decisions if d[3] is not None]
    if scales:
        res.scaled = round(sum(scales) / len(scales), 4)
    res.reflow = any(abs(e.push) >= 0.05 for e in edits)
    res.overlap_risk = any(m == EXACT and d > 0.05 for d, m, _w, _r in decisions)
    res.compensated = not all(e.aligned for e in edits)

    if res.repairs:
        res.missing_glyphs = sorted({ch for _f, ch in res.repairs})
        if all(f.coverage(ch)[0] == "unverified" for f, ch in res.repairs):
            res.coverage = "unverified"
            res.reason = "cannot verify that \"%s\" draws %s (font program not inspectable)" % (
                ", ".join(res.font_names), ", ".join(res.missing_glyphs))
        else:
            res.coverage = "absent"
            res.reason = "glyphs missing from the fonts of this line (%s): %s" % (
                ", ".join(res.font_names), ", ".join(res.missing_glyphs))
        return
    res.coverage = next((l for l in ("declare", "program") if l in levels), "certain")
    res.strategy = ALIGNE if all(e.aligned for e in edits) else REGROUPE
    res.ok = True


def unit_length(op) -> float:
    m = op.matrix
    return (m[0] ** 2 + m[1] ** 2) ** 0.5


def clash(edits: Sequence[LineEdit], taken: Dict[int, List[LineEdit]]) -> bool:
    """Reserves the cells of a replacement; True if another one holds some."""
    for e in edits:
        if any(e.lo < o.hi and o.lo < e.hi for o in taken.get(e.line.start, ())):
            return True
    for e in edits:
        taken.setdefault(e.line.start, []).append(e)
    return False


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------


def write_line(unit, edits: Sequence[LineEdit], builder_for, item,
               busy: frozenset = frozenset()) -> None:
    """
    Redraws the operators touched by the edits of one line.

    `item` builds an element of an instruction, `builder_for` gives the editable
    form of one. Every operator ends with the cursor exactly where it used to
    be, so nothing outside the line can notice. `busy`: operators that other
    replacements rewrite, to leave alone.
    """
    cells = edits[0].line.cells
    shift = [0.0] * len(cells)
    removed: Dict[Tuple[int, int], Optional[LineEdit]] = {}
    swapped: Dict[Tuple[int, int], str] = {}

    for e in edits:
        e.carried = sum(o.push for o in edits if o is not e)
        for i in e.followers if e.push else ():
            shift[i] += e.push
    for e in edits:
        if e.aligned:
            for cell, ch in zip(cells[e.lo:e.hi], e.text):
                if cell.phys is not None:
                    swapped[(cell.op, cell.code)] = ch
            continue
        real = [c for c in cells[e.lo:e.hi] if c.phys is not None]
        for c in real:
            removed[(c.op, c.code)] = None
        removed[(real[0].op, real[0].code)] = e

    moved = {(c.op, c.code): shift[i] for i, c in enumerate(cells) if c.phys is not None}
    start: Dict[int, float] = {}
    blocks: Dict[int, float] = {}
    for c in cells:
        if c.phys is not None and c.op not in start:
            start[c.op] = c.x0 - unit.ops[c.op].offset_at(c.code) * unit_length(unit.ops[c.op])

    # Exponents and unreadable symbols move as a block, with the text around.
    for e in edits:
        for a in e.attached if e.push else ():
            if a.op in busy or (a.op in start and a.op not in blocks):
                continue
            blocks[a.op] = blocks.get(a.op, 0.0) + e.push
            start[a.op] = a.x0
    for idx, push in blocks.items():
        moved.update({(idx, i): push for i in range(len(unit.ops[idx].codes))})

    for idx in start:
        op = unit.ops[idx]
        keys = [(idx, i) for i in range(len(op.codes))]
        if not any(k in removed or k in swapped or abs(moved.get(k, 0.0)) > _EPS
                   for k in keys):
            continue
        k_len = unit_length(op)
        size = op.font.code_len
        out: List = []
        buf = bytearray()
        cursor = want = 0.0

        def flush() -> None:
            if buf:
                out.append(item("str", data=bytes(buf)))
                buf.clear()

        def go_to(x: float) -> None:
            nonlocal cursor
            if abs(x - cursor) <= _EPS:
                return
            flush()
            unit_adv = op.fsize * op.th / 100000.0
            n = round((cursor - x) / unit_adv, 5)
            out.append(item("num", value=n))
            cursor -= n * unit_adv

        # A code with no character has no cell: it goes with the one before it.
        drift = next((moved[k] for k in keys if k in moved), 0.0)
        for i, key in enumerate(keys):
            adv = op.code_advance(i)
            if key in removed:
                e = removed[key]
                if e is not None:
                    go_to((e.x + shift[e.lo] - start[idx]) / k_len)
                    flush()
                    cursor += _write_block(op, e, out, item)
                want += adv
                continue
            drift = moved.get(key, drift)
            go_to(want + drift / k_len)
            if key in swapped:
                buf += op.font.encode_text(swapped[key])
                w = op.font.width_of_text(swapped[key]) - op.font.width_of_code(op.codes[i])
                cursor += adv + w / 1000.0 * op.fsize * op.th / 100.0
            else:
                buf += op.data[i * size:(i + 1) * size]
                cursor += adv
            want += adv
        go_to(want)
        flush()

        b = builder_for(op.instr)
        if not b.replace_elem(op.elem, out):
            raise ValueError("operand not found")
        if op.actual is not None and any(k in removed or k in swapped for k in keys):
            # The span states in clear the text it used to draw. Left alone, it
            # would keep answering with the old text to a copy or a search.
            builder_for(op.actual).drop_actual_text()


def _write_block(host, e: LineEdit, out: List, item) -> float:
    """Emits the new text at the cursor. Returns its advance."""
    total = 0.0
    if e.scale != 1.0:
        out.append(item("op", operands=[round(host.th * e.scale, 6)], operator="Tz"))
    current = host.font
    for op, text in e.runs:
        if op is None:
            gap = e.blank * len(text) * host.fsize        # user space / scale
            out.append(item("num", value=round(-100000.0 * gap / host.fsize / host.th, 5)))
            total += gap
            continue
        if op.font is not current:
            out.append(item("op", operands=[pikepdf.Name(op.font_key), host.fsize],
                            operator="Tf"))
            current = op.font
        data = op.font.encode_text(text)
        if data is None:
            raise ValueError("encoding impossible for \"%s\"" % text)
        out.append(item("str", data=data))
        total += _advance(op, text, host)
    if current is not host.font:
        out.append(item("op", operands=[pikepdf.Name(host.font_key), host.fsize],
                        operator="Tf"))
    if e.scale != 1.0:
        out.append(item("op", operands=[host.th], operator="Tz"))
    return total * e.scale
