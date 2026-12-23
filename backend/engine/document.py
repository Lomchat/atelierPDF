"""
Orchestration: analysis of a document, simulation, application, verification.
This is the layer the API exposes.

Two architectural choices that shape everything else:

1. **Internal state is never serialised** (date format, character references,
   fonts) to the client only to be received back. Everything is recomputed
   server-side from the PDF, the only source of truth. Since enumeration is
   purely deterministic, match ids are stable from one call to the next. The
   client only ever handles ids.

2. **Dates are just one finder among others.** The surgery engine replaces a
   range of characters with another piece of text; it has no idea what a date
   is. Searching for "Jean Dupont", searching for `FA-(\\d{4})` or searching
   for dates are three entry points into the same pipeline.
"""

from __future__ import annotations

import io
import re
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import fitz
import pikepdf

from . import layout, links
from .bidi import has_rtl
from .dates import DateMatch, apply_rule, find_dates, resolve_ambiguity
from . import loanfont
from .fontrepair import FontLibrary, repair_font, source_for
from .fonts import ABSENT, FontInfo
from .search import Finder, TextMatch, merge, run_finder
from .surgery import (_GAP_EM_THRESHOLD, ALIGNE, AUTO, EXACT, FIT, MOTS, PUSH, REFUS, REGROUPE,
                      Replacement, ReplacementResult, apply_replacements,
                      plan_replacement)
from .textmap import ContentUnit, build_units
from .verify import (collect_boxes, new_notdef, new_outside_page, new_overlaps,
                     search_rects, verify_documents)

CONTEXT_RADIUS = 46
MAX_MATCHES = 4000

# Parsing the content streams of a 300-page document costs some fifteen
# seconds. Interactive search restarts that work on every keystroke: without a
# cache, the interface would be unusable. Entries are never mutated — applying,
# for its part, always starts again from a fresh read.
_PARSE_MAX = 3
_parse_cache: "OrderedDict[str, tuple]" = OrderedDict()
_parse_lock = threading.Lock()


def parse_cached(pdf_bytes: bytes, key: Optional[str]):
    """(pikepdf, units, font_cache, fitz) — read-only."""
    if key:
        with _parse_lock:
            hit = _parse_cache.get(key)
            if hit is not None:
                _parse_cache.move_to_end(key)
                return hit

    pdf = _open(pdf_bytes)
    units, fonts = build_units(pdf)
    try:
        fdoc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception:
        pdf.close()
        raise ValueError("Cannot render")
    entry = (pdf, units, fonts, fdoc)

    if key:
        with _parse_lock:
            _parse_cache[key] = entry
            while len(_parse_cache) > _PARSE_MAX:
                _old_key, old = _parse_cache.popitem(last=False)
                for obj in (old[0], old[3]):
                    try:
                        obj.close()
                    except Exception:
                        pass
    return entry


def drop_cached(key: str) -> None:
    with _parse_lock:
        old = _parse_cache.pop(key, None)
    if old:
        for obj in (old[0], old[3]):
            try:
                obj.close()
            except Exception:
                pass


# --------------------------------------------------------------------------
# Exposed model
# --------------------------------------------------------------------------


@dataclass
class Occurrence:
    id: str
    page: int
    unit: str
    start: int
    end: int
    raw: str
    target: str                 # replacement proposed by the rule ("" = none)
    kind: str                   # text | regex | dates
    finder: str                 # id of the rule that found it
    context_before: str
    context_after: str
    font: str
    fonts: List[str]
    invisible: bool
    bbox: Optional[List[float]] = None
    gap_after: Optional[float] = None
    room: Optional[float] = None
    note: Optional[str] = None
    # date-specific fields
    iso: Optional[str] = None
    key: Optional[str] = None
    day: Optional[int] = None
    month: Optional[int] = None
    year: Optional[int] = None
    fmt_label: Optional[str] = None
    ambiguous: bool = False
    partial: bool = False
    confidence: float = 1.0

    key_sig: str = ""           # stable identity, see hit_key()

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Analysis:
    pages: int
    page_sizes: List[List[float]]
    occurrences: List[Occurrence]
    fonts: List[dict]
    convention: str
    warnings: List[str]
    encrypted: bool
    signed: bool
    scanned_pages: List[int]
    ocr_pages: List[int]
    finder_counts: Dict[str, int] = field(default_factory=dict)
    finder_errors: Dict[str, str] = field(default_factory=dict)
    producer: str = ""
    title: str = ""
    text_pages: int = 0
    truncated: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d["occurrences"] = [o.to_dict() for o in self.occurrences]
        return d


@dataclass
class Outcome:
    results: List[dict] = field(default_factory=list)
    repairs: List[dict] = field(default_factory=list)
    verification: Optional[dict] = None
    pdf_bytes: Optional[bytes] = None
    applied: int = 0
    refused: int = 0
    strategy_counts: Dict[str, int] = field(default_factory=dict)
    fit_counts: Dict[str, int] = field(default_factory=dict)
    touched_pages: List[int] = field(default_factory=list)
    # Blank boxes that appeared. Blind spot of pixel verification: they crop up
    # right where a change is expected, hence inside the mask.
    notdef: List[dict] = field(default_factory=list)
    # Text newly drawn over other text. Same blind spot: it happens on the rest
    # of a line, which is masked as soon as a replacement may push it.
    overlaps: List[dict] = field(default_factory=list)
    # Links whose target followed the text: {page, old, new}. No `new`: the text
    # changed but the link still opens the old address.
    links: List[dict] = field(default_factory=list)
    # Expected modification regions, per page. Kept so that the control image
    # shows *exactly* the mask that was used for verification: two different
    # masks would give two different verdicts.
    page_boxes: Dict[int, List[List[float]]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "results": self.results, "repairs": self.repairs,
            "verification": self.verification, "applied": self.applied,
            "refused": self.refused, "strategy_counts": self.strategy_counts,
            "fit_counts": self.fit_counts, "touched_pages": self.touched_pages,
            "notdef": self.notdef,
            "overlaps": self.overlaps,
            "links": self.links,
            "page_boxes": {str(k): v for k, v in self.page_boxes.items()},
        }


# --------------------------------------------------------------------------
# Page geometry
# --------------------------------------------------------------------------


@dataclass
class PageGeometry:
    """Words of the page, in the render frame, plus the edges of the text area."""

    words: List[Tuple[float, float, float, float]] = field(default_factory=list)
    right_limit: float = 0.0
    page_width: float = 0.0

    def measure(self, bbox: Sequence[float]) -> Tuple[Optional[float], float]:
        """
        (blank space up to the next word on the line, room up to the right edge).

        This is what makes it possible to tell a word in the flow of a sentence
        — which should be allowed to push the line — from a piece of text alone
        in a cell, whose region must be preserved.
        """
        x0, y0, x1, y1 = bbox[0], bbox[1], bbox[2], bbox[3]
        cy = (y0 + y1) / 2.0
        same_line = [w for w in self.words if w[1] < cy < w[3]]
        if not same_line:
            return None, max(0.0, self.right_limit - x1)

        after = [w for w in same_line if w[0] >= x1 - 0.5]
        gap = (min(w[0] for w in after) - x1) if after else None
        line_end = max(w[2] for w in same_line)
        return gap, max(0.0, self.right_limit - line_end)

    def line_box(self, bbox: Sequence[float]) -> List[float]:
        """Rectangle covering the end of the line, starting from the segment.

        When a replacement pushes the rest of the line, that region *must*
        change: it is therefore part of the expected modifications, otherwise
        the integrity check would report a drift that is in fact intended.
        """
        x0, y0, x1, y1 = bbox[0], bbox[1], bbox[2], bbox[3]
        cy = (y0 + y1) / 2.0
        same_line = [w for w in self.words if w[1] < cy < w[3]]
        top = min([w[1] for w in same_line], default=y0)
        bot = max([w[3] for w in same_line], default=y1)
        # Up to the edge of the page: text that pushes may very well spill past
        # the margin, and that region is expected too.
        right = max(self.page_width, self.right_limit, x1)
        # Vertical padding: the neighbouring glyphs on the line may rise higher
        # or drop lower than the replaced segment (parentheses, underscores,
        # accented capitals). Without it, their displacement falls outside the
        # mask and is wrongly reported as drift.
        pad = max(1.5, (y1 - y0) * 0.45)
        return [min(x0, x1), min(top, y0) - pad, right, max(bot, y1) + pad]


_geom_cache: "OrderedDict[str, PageGeometry]" = OrderedDict()
_GEOM_MAX = 1200


def page_geometry_cached(page, key: Optional[str], pno: int) -> PageGeometry:
    """Geometry does not depend on the search rules: it is computed once per
    page and reused on every keystroke of the user."""
    if not key:
        return page_geometry(page)
    ck = "%s#%d" % (key, pno)
    with _parse_lock:
        hit = _geom_cache.get(ck)
        if hit is not None:
            _geom_cache.move_to_end(ck)
            return hit
    geom = page_geometry(page)
    with _parse_lock:
        _geom_cache[ck] = geom
        while len(_geom_cache) > _GEOM_MAX:
            _geom_cache.popitem(last=False)
    return geom


def page_geometry(page) -> PageGeometry:
    try:
        m = page.rotation_matrix
    except Exception:
        m = None
    words: List[Tuple[float, float, float, float]] = []
    try:
        for w in page.get_text("words"):
            r = fitz.Rect(w[0], w[1], w[2], w[3])
            if m is not None:
                r = r * m
            words.append((min(r.x0, r.x1), min(r.y0, r.y1),
                          max(r.x0, r.x1), max(r.y0, r.y1)))
    except Exception:
        pass
    try:
        width = float(page.rect.width)
    except Exception:
        width = 0.0

    if words:
        # The observed right edge underestimates the usable area when the last
        # line of a paragraph is short. We correct it with the assumption of
        # symmetric margins, very reliable on a laid-out document.
        observed = max(w[2] for w in words)
        left = min(w[0] for w in words)
        right = max(observed, width - left) if width else observed
    else:
        right = width * 0.94
    return PageGeometry(words=words, right_limit=right, page_width=width)


# --------------------------------------------------------------------------
# Utilities
# --------------------------------------------------------------------------


def space_on_line(unit: ContentUnit, edit: layout.LineEdit, page, geom: PageGeometry
                  ) -> Tuple[Optional[float], float]:
    """
    (blank next to the text, room for the line to grow) for a line laid out
    again, on the side it grows towards: the left on a Hebrew line.
    """
    line, tail = edit.line, edit.tail
    box = baseline_box(line, edit.x0, edit.x1, edit.em, page)
    if box is None:
        return None, 0.0
    edge = baseline_box(line, *tail, edit.em, page) if tail else box
    # On a line that does not run across the page as displayed, the measurements
    # below mean nothing. What is written in the same direction still does.
    m, (ux, uy) = _page_transform(page), line.axis
    if ux * m.a + uy * m.c <= 0 or abs(ux * m.b + uy * m.d) > 1e-3:
        lo, hi = tail or (edit.x0, edit.x1)
        clear = layout.clearance(unit, line.axis, line.offset, edit.em,
                                 lo if edit.left else hi, edit.left)
        start, end = layout.text_limits(unit, line.axis)
        room = (lo - start if edit.left else end - hi) if clear is None \
            else clear - layout.CLEAR_EM * edit.em
        return (0.0 if tail else clear), max(0.0, room)

    cy = (box[1] + box[3]) / 2.0
    others = [w for w in geom.words if w[1] < cy < w[3]]
    if edit.left:
        far = edge[0]
        stops = [far - w[2] for w in others if w[2] <= far + 0.5]
        left = min((w[0] for w in geom.words), default=0.0)
        margin = far - min(left, max(0.0, geom.page_width - geom.right_limit))
    else:
        far = edge[2]
        stops = [w[0] - far for w in others if w[0] >= far - 0.5]
        margin = geom.right_limit - far
    lo, hi = tail or (edit.x0, edit.x1)
    clear = layout.clearance(unit, line.axis, line.offset, edit.em,
                             lo if edit.left else hi, edit.left)
    if clear is not None:
        stops.append(clear)
    # We stay clear of a neighbour, by twice the width of a space.
    blank = min(stops) if stops else None
    room = margin if blank is None else blank - layout.CLEAR_EM * edit.em
    column = layout.column_of(unit, line.axis, *layout.ink_extent(edit))
    if column:
        room = min(room, lo - column[0] if edit.left else column[1] - hi)
    if tail:
        near = edit.x0 - tail[1] if edit.left else tail[0] - edit.x1
        return max(0.0, near), max(0.0, room)
    return (None if blank is None else max(0.0, blank)), max(0.0, room)


def baseline_box(line: layout.Line, x0: float, x1: float, em: float, page
                 ) -> Optional[List[float]]:
    """Rectangle around a piece of a line, in the frame of the render."""
    m = _page_transform(page)
    if m is None:
        return None
    (ux, uy), d = line.axis, line.offset
    pts = [fitz.Point(x * ux - y * uy, x * uy + y * ux) * m
           for x in (x0, x1) for y in (d - 0.35 * em, d + 1.1 * em)]
    return [min(p.x for p in pts), min(p.y for p in pts),
            max(p.x for p in pts), max(p.y for p in pts)]


def gap_to_next_glyph(unit: ContentUnit, end: int, page,
                      bbox: Sequence[float]) -> Optional[float]:
    """
    Distance to the next **glyph** on the same line, in points.

    Definitely not to the next word: MuPDF considers "hwloc-bind" a single
    word, so the measured blank was the one after the whole token. As a result,
    replacing "hwloc" with "topolib" crushed the hyphen and produced
    "topolibbind". We therefore measure on our own extraction, which knows the
    exact position of every drawn character.

    None means "nothing left on this line".
    """
    n = len(unit.char_refs)
    h = max(1.0, bbox[3] - bbox[1])
    cy = (bbox[1] + bbox[3]) / 2.0
    i = end
    while i < n and unit.text[i] != "\n":
        if unit.char_refs[i] is not None:
            nb = occurrence_bbox(unit, (i,), page)
            if not nb:
                return None
            # The next character must be on the same line and to the right,
            # otherwise the segment is at the end of a line or of a column.
            if abs((nb[1] + nb[3]) / 2.0 - cy) > h * 0.6:
                return None
            return max(0.0, nb[0] - bbox[2])
        i += 1
    return None


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _detect_signed(pdf: pikepdf.Pdf) -> bool:
    try:
        acro = pdf.Root.get("/AcroForm")
        if acro is None:
            return False
        sf = acro.get("/SigFlags")
        if sf is not None and int(sf) & 1:
            return True
        fields = acro.get("/Fields")
        if fields is not None:
            for f in fields:
                if str(f.get("/FT") or "") == "/Sig":
                    return True
    except Exception:
        pass
    return False


def _page_is_scan(fdoc: fitz.Document, pno: int) -> Tuple[bool, bool]:
    try:
        page = fdoc[pno]
        text = page.get_text("text").strip()
        has_image = bool(page.get_images(full=True))
        if not text:
            return has_image, False
        try:
            spans = page.get_texttrace() or []
            invisible = bool(spans) and all(int(s.get("type", 0)) == 3 for s in spans)
        except Exception:
            invisible = False
        return False, (invisible and has_image)
    except Exception:
        return False, False


# --------------------------------------------------------------------------
# Unified enumeration
# --------------------------------------------------------------------------


def hit_key(page: int, unit_id: str, start: int, raw: str) -> str:
    """
    *Stable* identity of a match, independent of the enumeration rank.

    The ids (`p0-1`, `p0-2`…) are assigned in document order and shift as soon
    as a rule changes. Anything that must survive a change of rules — first and
    foremost the matches the user has unchecked — is therefore located by its
    real position in the stream.
    """
    return "%d\u0001%s\u0001%d\u0001%s" % (page, unit_id, start, raw)


@dataclass
class _Hit:
    ident: str
    unit: ContentUnit
    start: int
    end: int
    raw: str
    kind: str
    finder: str
    target: str
    date: Optional[DateMatch] = None

    # `start` and `end` are positions in the text as it is read. These two give
    # the way back to the stream; `plain` is None when the order differs.
    @property
    def indices(self) -> List[int]:
        return self.unit.view.indices(self.start, self.end)

    @property
    def plain(self) -> Optional[Tuple[int, int]]:
        return self.unit.view.plain_range(self.start, self.end)


def _enumerate(units: List[ContentUnit], finders: Sequence[Finder],
               date_rule: Optional[dict], locale_hint: str
               ) -> Tuple[List[_Hit], str, Dict[str, int], bool]:
    """
    Runs every finder over every unit, in a stable order.

    The order is: units in document order, then position within the unit. It
    does not depend on the order of the rules, which guarantees that the ids
    stay the same between the simulation and the application.
    """
    active = [f for f in finders if f.enabled]
    wants_dates = any(f.kind == "dates" for f in active)

    # All dates must be collected first, so that the day/month convention of
    # the document can be deduced before any target is computed.
    date_hits: Dict[str, List[DateMatch]] = {}
    all_dates: List[DateMatch] = []
    if wants_dates:
        include_years = any(f.kind == "dates" and f.query == "years" for f in active)
        for u in units:
            if u.parse_error:
                continue
            ms = find_dates(u.view.text, include_years=include_years)
            date_hits[u.unit_id] = ms
            all_dates.extend(ms)
    convention = resolve_ambiguity(all_dates, locale_hint) if all_dates else "unknown"

    date_finder = next((f for f in active if f.kind == "dates"), None)

    hits: List[_Hit] = []
    counts: Dict[str, int] = {f.id: 0 for f in active}
    truncated = False
    n = 0

    for u in units:
        if u.parse_error:
            continue

        raw_matches: List[TextMatch] = []
        for f in active:
            if f.kind == "dates":
                continue
            raw_matches.extend(run_finder(f, u.view.text))

        if wants_dates and date_finder is not None:
            for m in date_hits.get(u.unit_id, []):
                target = apply_rule(m, date_rule) if date_rule else None
                raw_matches.append(TextMatch(
                    finder_id=date_finder.id, start=m.start, end=m.end,
                    raw=m.raw, target=target or "", kind="dates"))

        for tm in merge(raw_matches):
            if len(hits) >= MAX_MATCHES:
                truncated = True
                break
            n += 1
            date_obj = None
            if tm.kind == "dates":
                date_obj = next((d for d in date_hits.get(u.unit_id, [])
                                 if d.start == tm.start and d.end == tm.end), None)
            hits.append(_Hit(ident="%s-%d" % (u.unit_id, n), unit=u,
                             start=tm.start, end=tm.end, raw=tm.raw,
                             kind=tm.kind, finder=tm.finder_id,
                             target=tm.target, date=date_obj))
            counts[tm.finder_id] = counts.get(tm.finder_id, 0) + 1
        if truncated:
            break

    return hits, convention, counts, truncated


def _match_fonts(u: ContentUnit, indices: Sequence[int]):
    try:
        refs = [u.char_refs[i] for i in indices if u.char_refs[i] is not None]
        ops = [u.ops[r.op_index] for r in refs]
        if not ops:
            return [], False, None
        return (sorted({o.font.display_name for o in ops}),
                all(o.tmode == 3 for o in ops), ops[0].font)
    except Exception:
        return [], False, None


def _page_transform(page):
    """
    Complete matrix: PDF user space -> render space.

    MuPDF's `transformation_matrix` encapsulates both the cropping (a CropBox
    different from the MediaBox shifts the whole page, and some documents abuse
    it) and the flip of the vertical axis. `rotation_matrix` composes with it to
    give the frame of the image actually rendered. Doing that computation by
    hand amounts to reimplementing both, with the bugs thrown in.
    """
    try:
        return page.transformation_matrix * page.rotation_matrix
    except Exception:
        try:
            return page.transformation_matrix
        except Exception:
            return None


def occurrence_bbox(unit: ContentUnit, indices: Sequence[int], page,
                    extra: float = 0.0) -> Optional[List[float]]:
    """
    Exact rectangle of a segment, computed from the matrices of the stream.

    MuPDF's `search_for` is deliberately not used: that search is
    case-insensitive, so "Memcheck" and "memcheck" get mixed up and the pairing
    of rectangles goes haywire as soon as a document contains both. Here the
    position comes from the stream itself, so it is exact and free of any
    possible ambiguity.
    """
    try:
        refs = [unit.char_refs[i] for i in indices if unit.char_refs[i] is not None]
        if not refs:
            return None
        boxes = []
        by_op: Dict[int, List[int]] = {}
        for r in refs:
            by_op.setdefault(r.op_index, []).append(r.code_index)
        last_op = max(by_op)
        for op_index, idxs in by_op.items():
            op = unit.ops[op_index]
            # Any lengthening happens at the end of the segment: it is only
            # added to the last operator involved.
            boxes.append(op.bbox(min(idxs), max(idxs) + 1,
                                 extra if op_index == last_op else 0.0))
        x0 = min(b[0] for b in boxes); y0 = min(b[1] for b in boxes)
        x1 = max(b[2] for b in boxes); y1 = max(b[3] for b in boxes)
    except Exception:
        return None

    m = _page_transform(page)
    if m is None:
        return None
    try:
        r = fitz.Rect(x0, y0, x1, y1) * m
        a = [min(r.x0, r.x1), min(r.y0, r.y1), max(r.x0, r.x1), max(r.y0, r.y1)]
    except Exception:
        return None
    return [round(v, 2) for v in a]


def _assign_boxes(fdoc: fitz.Document, hits: Sequence[_Hit]) -> Dict[str, List[float]]:
    pages: Dict[int, object] = {}
    out: Dict[str, List[float]] = {}
    for h in hits:
        pno = h.unit.page_number
        if pno not in pages:
            try:
                pages[pno] = fdoc[pno]
            except Exception:
                pages[pno] = None
        page = pages[pno]
        if page is None:
            continue
        b = occurrence_bbox(h.unit, h.indices, page)
        if b:
            out[h.ident] = b
    return out


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------


def _open(pdf_bytes: bytes):
    try:
        pdf = pikepdf.open(io.BytesIO(pdf_bytes))
    except pikepdf.PasswordError:
        raise ValueError("This PDF is password-protected.")
    except Exception as e:
        raise ValueError("Unreadable PDF: %s" % e)
    return pdf


def analyze(pdf_bytes: bytes, finders: Sequence[Finder],
            date_rule: Optional[dict] = None, locale_hint: str = "fr",
            cache_key: Optional[str] = None) -> Analysis:
    warnings: List[str] = []
    pdf, units, font_cache, fdoc = parse_cached(pdf_bytes, cache_key)

    encrypted = bool(pdf.is_encrypted)
    if encrypted:
        warnings.append("Encrypted document: it will be rewritten unencrypted, "
                        "the printing and copying restrictions will be lost.")
    signed = _detect_signed(pdf)
    if signed:
        warnings.append("Digital signature detected. Any change will "
                        "invalidate it — that is what a signature is for.")

    for u in units:
        if u.parse_error:
            warnings.append("Unreadable content stream (%s): %s"
                            % (u.unit_id, u.parse_error))

    finder_errors = {}
    for f in finders:
        err = f.error()
        if err:
            finder_errors[f.id] = err

    hits, convention, counts, truncated = _enumerate(
        units, finders, date_rule, locale_hint)
    boxes = _assign_boxes(fdoc, hits)

    geoms: Dict[int, PageGeometry] = {}
    for h in hits:
        if h.unit.page_number not in geoms:
            try:
                geoms[h.unit.page_number] = page_geometry_cached(
                    fdoc[h.unit.page_number], cache_key, h.unit.page_number)
            except Exception:
                geoms[h.unit.page_number] = PageGeometry()

    occurrences: List[Occurrence] = []
    for h in hits:
        fonts, invisible, _fi = _match_fonts(h.unit, h.indices)
        bbox = boxes.get(h.ident)
        gap = room = None
        if bbox:
            _g, room = geoms[h.unit.page_number].measure(bbox)
            if h.plain:
                gap = gap_to_next_glyph(h.unit, h.plain[1], fdoc[h.unit.page_number], bbox)
            else:
                edits, _why = layout.make_edits(h.unit, h.start, h.end, h.raw)
                if edits:
                    gap, room = space_on_line(h.unit, edits[0], fdoc[h.unit.page_number],
                                              geoms[h.unit.page_number])

        occ = Occurrence(
            id=h.ident, page=h.unit.page_number, unit=h.unit.unit_id,
            start=h.start, end=h.end, raw=h.raw, target=h.target,
            kind=h.kind, finder=h.finder,
            context_before=_clean(h.unit.view.text[max(0, h.start - CONTEXT_RADIUS):h.start]),
            context_after=_clean(h.unit.view.text[h.end:h.end + CONTEXT_RADIUS]),
            font=fonts[0] if fonts else "?", fonts=fonts,
            invisible=invisible, bbox=bbox,
            key_sig=hit_key(h.unit.page_number, h.unit.unit_id, h.start, h.raw),
            gap_after=round(gap, 2) if gap is not None else None,
            room=round(room, 2) if room is not None else None,
        )
        if h.date is not None:
            d = h.date
            occ.iso, occ.key = d.iso, d.key
            occ.day, occ.month, occ.year = d.day, d.month, d.year
            occ.fmt_label = d.fmt.describe()
            occ.ambiguous, occ.partial = d.ambiguous, d.partial
            occ.confidence = round(d.confidence, 2)
        if invisible:
            occ.note = ("Invisible OCR layer laid over an image: changing this "
                        "text does not change what is visible.")
        elif h.unit.kind == "xobject" and h.unit.instance_count > 1:
            occ.note = ("Reused block, drawn %d times in the document. "
                        "The change will apply everywhere." % h.unit.instance_count)
        occurrences.append(occ)

    if truncated:
        warnings.append("More than %d matches: the list has been truncated. "
                        "Narrow down your search." % MAX_MATCHES)

    scanned, ocr, text_pages = [], [], 0
    for pno in range(fdoc.page_count):
        s, o = _page_is_scan(fdoc, pno)
        if s:
            scanned.append(pno)
        else:
            text_pages += 1
        if o:
            ocr.append(pno)

    if scanned:
        warnings.append(
            "Page(s) %s: no text layer, these are images. Nothing there can be "
            "changed without OCR."
            % ", ".join(str(p + 1) for p in scanned))
    if ocr:
        warnings.append(
            "Page(s) %s: the text is an invisible OCR layer on top of an "
            "image. Changing it does not change the render."
            % ", ".join(str(p + 1) for p in ocr))

    fonts_summary = []
    for fi in font_cache.values():
        s = fi.summary()
        fonts_summary.append(s)
        if not s["editable"]:
            warnings.append('Font "%s" is not editable: %s'
                            % (s["name"], s["reason"]))

    page_sizes = [[round(fdoc[p].rect.width, 2), round(fdoc[p].rect.height, 2)]
                  for p in range(fdoc.page_count)]
    meta = fdoc.metadata or {}
    out = Analysis(
        pages=fdoc.page_count, page_sizes=page_sizes, occurrences=occurrences,
        fonts=fonts_summary, convention=convention, warnings=warnings,
        encrypted=encrypted, signed=signed, scanned_pages=scanned, ocr_pages=ocr,
        finder_counts=counts, finder_errors=finder_errors,
        producer=(meta.get("producer") or "")[:140],
        title=(meta.get("title") or "")[:140], text_pages=text_pages,
        truncated=truncated,
    )
    return out


# --------------------------------------------------------------------------
# Simulation and application
# --------------------------------------------------------------------------


def process(pdf_bytes: bytes, finders: Sequence[Finder],
            date_rule: Optional[dict] = None,
            overrides: Optional[Dict[str, str]] = None,
            selection: Optional[Sequence[str]] = None,
            exclude: Optional[Sequence[str]] = None,
            fits: Optional[Dict[str, str]] = None,
            anchors: Optional[Dict[str, str]] = None,
            locale_hint: str = "fr", auto_repair: bool = True,
            verify: bool = True, dry_run: bool = False,
            font_library: Optional[FontLibrary] = None,
            extra_font_paths: Optional[Dict[str, str]] = None,
            cache_key: Optional[str] = None) -> Outcome:
    """
    Computes the replacements, then (unless `dry_run`) applies and verifies them.

    `overrides` {id: forced text} takes precedence over the finder's rule.
    `fits`      {id: auto|exact|fit|push} forces the width handling.
    `exclude`   stable identities (see hit_key) *not* to process.

    Removal is done by exclusion, never by an allowlist. An allowlist computed
    by the client becomes wrong as soon as its rules change: it is enough to
    apply while a search is still in flight for the server to receive one rule
    more and a selection from before — and silently drop the new match. By
    excluding only what is explicitly unchecked, a synchronisation lag can no
    longer remove anything at all.
    """
    overrides = overrides or {}
    fits = fits or {}
    anchors = anchors or {}
    sel = set(selection) if selection is not None else None
    excluded = set(exclude or ())

    # Applying modifies the document: it always starts again from a fresh read
    # so as never to dirty a shared cache entry.
    if dry_run:
        pdf, units, font_cache, fdoc = parse_cached(pdf_bytes, cache_key)
        owned = False
    else:
        pdf = _open(pdf_bytes)
        units, font_cache = build_units(pdf)
        fdoc = fitz.open(stream=pdf_bytes, filetype="pdf")
        owned = True

    hits, _conv, _counts, _tr = _enumerate(units, finders, date_rule, locale_hint)

    geoms: Dict[int, PageGeometry] = {}
    boxes: Dict[str, List[float]] = {}
    try:
        boxes = _assign_boxes(fdoc, hits)
        for h in hits:
            if h.unit.page_number not in geoms:
                geoms[h.unit.page_number] = page_geometry_cached(
                    fdoc[h.unit.page_number], cache_key if dry_run else None,
                    h.unit.page_number)
    except Exception:
        pass

    by_unit: Dict[str, List[Replacement]] = {}
    chosen_anchors: Dict[str, str] = {}
    hit_by_id: Dict[str, _Hit] = {h.ident: h for h in hits}
    # Pieces already claimed on the lines laid out again, per unit then per line.
    taken: Dict[str, Dict[int, List[layout.LineEdit]]] = {}

    wanted: List[Tuple[_Hit, str]] = []
    for h in hits:
        if hit_key(h.unit.page_number, h.unit.unit_id, h.start, h.raw) in excluded:
            continue
        if sel is not None and h.ident not in sel:
            continue
        target = overrides.get(h.ident, h.target)
        if target and target != h.raw:
            wanted.append((h, target))
    simple = {h.ident: _in_place(h, target, boxes.get(h.ident), fdoc, geoms,
                                 fits.get(h.ident), anchors.get(h.ident))
              for h, target in wanted if h.plain is not None and not has_rtl(target)}
    whole_lines = _whole_lines(wanted, simple, fdoc, geoms)

    for h, target in wanted:
        if h.ident in whole_lines:
            rep = _laid_out(h, target, whole_lines[h.ident], fdoc, geoms,
                            taken.setdefault(h.unit.unit_id, {}),
                            fits.get(h.ident, AUTO), anchors.get(h.ident))
        else:
            rep = simple[h.ident]
            chosen_anchors[h.ident] = rep.anchor
        by_unit.setdefault(h.unit.unit_id, []).append(rep)

    unit_by_id = {u.unit_id: u for u in units}

    def settle_lines() -> None:
        for uid, per_line in taken.items():
            for edits in per_line.values():
                layout.share_room(unit_by_id[uid], edits)

    settle_lines()
    page_of_unit = {u.unit_id: u.page_number for u in units}

    repairs: List[dict] = []
    if auto_repair and not dry_run:
        repairs = _repair_pass(pdf, unit_by_id, by_unit, font_cache,
                               font_library, extra_font_paths)
        if repairs:
            settle_lines()        # the width of the added glyphs is now known

    if dry_run:
        results = []
        cache: Dict[str, Optional[str]] = {}
        for uid, reps in by_unit.items():
            u = unit_by_id[uid]
            for rep in reps:
                r = plan_replacement(u, rep)
                d = _result_dict(r, page_of_unit.get(uid, 0))
                if not r.ok and r.missing_glyphs:
                    names = [_can_repair(fi, chars, font_library, extra_font_paths, cache)
                             for fi, chars in _to_repair(u, rep, r)]
                    d["repairable"] = ", ".join(dict.fromkeys(names)) \
                        if names and all(names) else None
                results.append(d)
        return _summarize(results, [], None, None)

    # Before anything moves: which link lies on which text
    targets = links.collect(pdf, lambda pno, rect: _to_render(fdoc[pno], rect))
    all_results: List[ReplacementResult] = []
    for uid, reps in by_unit.items():
        res, _changed = apply_replacements(pdf, unit_by_id[uid], reps)
        all_results.extend(res)
        _stretch_links(pdf, unit_by_id[uid], reps)
    followed = _follow_links(targets, wanted, all_results, boxes, fdoc)

    buf = io.BytesIO()
    pdf.save(buf, linearize=False)
    out_bytes = buf.getvalue()
    if owned:
        pdf.close()

    # --- verification masks -----------------------------------------------
    page_boxes: Dict[int, List[List[float]]] = {}
    edits_of = {rep.ident: rep.edits for reps in by_unit.values() for rep in reps
                if rep.edits is not None}
    zones: Dict[str, List[List[float]]] = {}
    reach: Dict[str, List[List[float]]] = {}      # all that each one may touch
    try:
        before = fitz.open(stream=pdf_bytes, filetype="pdf")
        after = fitz.open(stream=out_bytes, filetype="pdf")
        for r in all_results:
            if not r.ok:
                continue
            pno = page_of_unit.get(r.unit_id, 0)
            box = page_boxes.setdefault(pno, [])
            h = hit_by_id.get(r.ident)

            if r.ident in edits_of:
                # Lines laid out again know exactly which part of them changes.
                zones[r.ident] = [
                    b for e in edits_of[r.ident]
                    for b in [baseline_box(e.line, e.extent[0] - 1.0, e.extent[1] + 1.0,
                                           e.em, before[pno])] if b]
                box.extend(zones[r.ident])
                reach[r.ident] = zones[r.ident]
                continue
            first = len(box)

            # The expected region is computed, not searched for: we project the
            # original box lengthened by the advance width delta. Searching for
            # the new string in the produced document would be both slow and
            # wrong (MuPDF's search ignores case).
            if h is not None:
                grown = occurrence_bbox(h.unit, h.indices, before[pno],
                                        extra=max(0.0, r.width_delta) + 1.0)
                if grown:
                    if chosen_anchors.get(r.ident) == "right":
                        grown[0] -= max(0.0, r.width_delta) + 1.0
                    elif chosen_anchors.get(r.ident) == "center":
                        grown[0] -= max(0.0, r.width_delta) / 2 + 1.0
                    box.append(grown)
            bbox = boxes.get(r.ident)
            if bbox:
                box.append(bbox)
            # A replacement that pushes the line moves everything that follows:
            # it is intended, hence expected, hence masked.
            if r.reflow and bbox and pno in geoms:
                box.append(geoms[pno].line_box(bbox))
            reach[r.ident] = box[first:]
        before.close()
        after.close()
    except Exception:
        pass
    if owned:
        try:
            fdoc.close()
        except Exception:
            pass

    verification = None
    if verify and page_boxes:
        verification = verify_documents(pdf_bytes, out_bytes, page_boxes).to_dict()

    # --- blank boxes ------------------------------------------------------
    tofu: List[dict] = []
    if verify:
        try:
            tofu = new_notdef(pdf_bytes, out_bytes)
        except Exception:
            tofu = []

    if verify and page_boxes:
        try:
            clipped = new_outside_page(pdf_bytes, out_bytes)
            if clipped:
                verification = verification or {}
                verification.update(acceptable=False, severity="drift", outside_page_glyphs=clipped)
        except Exception as exc:
            verification = verification or {}
            verification.update(acceptable=False, error="Page-boundary verification failed: %s" % exc)

    results = [_result_dict(r, page_of_unit.get(r.unit_id, 0)) for r in all_results]

    if tofu:
        _attribute_notdef(tofu, results, boxes, zones)
        if verification is not None:
            # A blank box is an outright failure, whatever the pixel count may
            # say: the produced document is visibly broken.
            verification["severity"] = "drift"
            verification["acceptable"] = False
            verification["notdef_total"] = len(tofu)

    overlaps: List[dict] = []
    if verify and page_boxes:
        try:
            overlaps = new_overlaps(pdf_bytes, out_bytes, sorted(page_boxes))
        except Exception as exc:
            verification = verification or {}
            verification.update(acceptable=False, error="Overlap verification failed: %s" % exc)
    if overlaps:
        _attribute_overlaps(overlaps, results, reach)
        verification = verification or {}
        verification.update(acceptable=False, severity="drift",
                            overlap_total=len(overlaps))

    outcome = _summarize(results, repairs, verification, out_bytes,
                         sorted(page_boxes.keys()))
    outcome.page_boxes = page_boxes
    outcome.notdef = tofu
    outcome.overlaps = overlaps
    outcome.links = followed
    return outcome


def _attribute_overlaps(overlaps: List[dict], results: List[dict],
                        reach: Dict[str, List[List[float]]]) -> None:
    """Attaches each overlap to the replacement behind it, the closest one."""
    for e in overlaps:
        x, y = (e["bbox"][0] + e["bbox"][2]) / 2.0, (e["bbox"][1] + e["bbox"][3]) / 2.0
        near = [(min(b[2] - b[0] for b in reach[r["id"]]), n) for n, r in enumerate(results)
                if r["ok"] and r["page"] == e["page"]
                and any(b[0] - 3 <= x <= b[2] + 3 and b[1] - 3 <= y <= b[3] + 3
                        for b in reach.get(r["id"], ()))]
        if near:
            r = results[min(near)[1]]
            r["overlaps"] = True
            e.update(result_id=r["id"], old=r["old"], new=r["new"])


def _attribute_notdef(tofu: List[dict], results: List[dict],
                      boxes: Dict[str, List[float]],
                      zones: Dict[str, List[List[float]]]) -> None:
    """Attaches each blank box to the replacement that produced it."""
    by_id = {r["id"]: r for r in results}
    for e in tofu:
        bb = e.get("bbox")
        if not bb:
            continue
        best = None
        for ident, ob in boxes.items():
            r = by_id.get(ident)
            if r is None or r.get("page") != e["page"] or not r.get("ok"):
                continue
            # Does the blank box fall inside the region of the replacement,
            # widened by any lengthening?
            x1 = ob[2] + max(0.0, r.get("width_delta") or 0.0)
            if any(z[0] - 2 <= bb[0] and bb[2] <= z[2] + 2 and
                   z[1] - 2 <= (bb[1] + bb[3]) / 2 <= z[3] + 2
                   for z in zones.get(ident) or [[ob[0], ob[1], x1, ob[3]]]):
                best = r
                break
        if best is not None:
            e["result_id"] = best["id"]
            best.setdefault("notdef_chars", []).append(e["char"])
            best["ok"] = False
            best["strategy"] = REFUS
            best["reason"] = ('the render produces a blank box for "%s": the '
                              'embedded font declares this character but does '
                              'not draw it'
                              % "".join(dict.fromkeys(best["notdef_chars"])))


def _summarize(results, repairs, verification, pdf_bytes, touched=None) -> Outcome:
    counts: Dict[str, int] = {}
    fits: Dict[str, int] = {}
    for r in results:
        counts[r["strategy"]] = counts.get(r["strategy"], 0) + 1
        if r["ok"]:
            fits[r["fit_used"]] = fits.get(r["fit_used"], 0) + 1
    return Outcome(
        results=sorted(results, key=lambda r: (r["page"], r["id"])),
        repairs=repairs, verification=verification, pdf_bytes=pdf_bytes,
        applied=sum(1 for r in results if r["ok"]),
        refused=sum(1 for r in results if not r["ok"]),
        strategy_counts=counts, fit_counts=fits,
        touched_pages=touched if touched is not None
        else sorted({r["page"] for r in results}),
    )


def _in_place(h: _Hit, target: str, bbox: Optional[Sequence[float]], fdoc, geoms,
              fit: Optional[str], anchor: Optional[str]) -> Replacement:
    """A replacement left to surgery.py: the string is edited where it stands."""
    pno = h.unit.page_number
    gap = room = None
    auto_anchor, auto_fit = "left", AUTO
    if bbox and pno in geoms:
        geom = geoms[pno]
        gap, room = geom.measure(bbox)
        try:
            # A different content run/column can be the next obstacle.
            glyph = gap_to_next_glyph(h.unit, h.plain[1], fdoc[pno], bbox)
            if glyph is not None:
                gap = glyph if gap is None else min(gap, glyph)
        except Exception:
            pass
        if gap is None:
            # Right-aligned labels at the page edge must expand to the left.
            # Only use this when the available line to the left is empty.
            cy = (bbox[1] + bbox[3]) / 2
            preceding = [w for w in geom.words if w[1] < cy < w[3] and w[2] < bbox[0] - 1]
            if not preceding and bbox[0] > geom.page_width * .65 \
                    and abs(bbox[2] - geom.right_limit) < 6:
                auto_anchor, auto_fit = "right", EXACT
    return Replacement(
        unit_id=h.unit.unit_id, start=h.plain[0], end=h.plain[1], new_text=target,
        anchor=anchor or auto_anchor, fit=fit or auto_fit,
        ident=h.ident, gap_after=gap, room=room)


def _falls_short(h: _Hit, rep: Replacement, page) -> bool:
    """
    Is there more to do than editing the string? A text to condense, one that is
    aligned on something else than its start, an underline to stretch...
    """
    res = plan_replacement(h.unit, rep)
    if not res.ok:
        # The layout can borrow a letter from another font, and a blank needs no
        # glyph there: it is a distance.
        return True
    if res.strategy == ALIGNE or rep.fit != AUTO:
        return False
    if res.scaled is not None and res.scaled < 0.97:
        return True
    line = layout.line_extent(h.unit, *h.plain)
    return line is not None and (
        layout.alignment(h.unit, line.axis, line.perp, line.ink0, line.ink1,
                         _page_middle(h.unit, page)) != "left"
        or bool(layout.underlines(h.unit, line.perp, line.em, line.x0, line.x1)))


def _whole_lines(wanted: Sequence[Tuple[_Hit, str]], simple: Dict[str, Replacement],
                 fdoc, geoms) -> Dict[str, Tuple[List[layout.LineEdit], Optional[str]]]:
    """
    Which replacements need their line laid out again, and what they become.

    Decided for all the replacements of a line together: if one needs it, the
    others follow, since the two ways of writing cannot share a line.
    """
    groups: Dict[tuple, List[int]] = {}       # line -> its replacements
    for n, (h, _target) in enumerate(wanted):
        for first, last, _a, _b in h.unit.view.segments(h.start, h.end):
            row = layout.row_of(h.unit, first, last)[0][0]
            members = groups.setdefault((h.unit.unit_id, row), [])
            if n not in members[-1:]:
                members.append(n)

    links: Dict[int, List[List[int]]] = {}
    for members in groups.values():
        for n in members:
            links.setdefault(n, []).append(members)

    out: Dict[str, Tuple[List[layout.LineEdit], Optional[str]]] = {}
    seen = set()
    for n in links:
        if n in seen:
            continue
        seen.add(n)
        group, stack = [], [n]
        while stack:
            i = stack.pop()
            group.append(wanted[i])
            for members in links[i]:
                fresh = [k for k in members if k not in seen]
                seen.update(fresh)
                stack.extend(fresh)

        forced = any(h.plain is None or has_rtl(target) for h, target in group)
        # Several replacements on a line share its room, which takes a view of
        # the whole; one alone can often be made where it stands.
        if not forced and len(group) == 1 and not (
                _cut_off(group[0][0], fdoc, geoms)
                or _falls_short(group[0][0], simple[group[0][0].ident],
                                fdoc[group[0][0].unit.page_number])):
            continue
        made = {h.ident: layout.make_edits(h.unit, h.start, h.end, target)
                for h, target in group}
        # Latin text that cannot be laid out is still better edited in place.
        if forced or not any(why == layout.SCATTERED for _e, why in made.values()):
            out.update(made)
    return out


def _cut_off(h: _Hit, fdoc, geoms) -> bool:
    """Would a longer text run into something the cursor does not carry along?"""
    _start, stop, first, last = h.unit.view.segments(h.start, h.end)[-1]
    offset = h.plain[1] - h.end          # from the view to unit.text
    first, last, stop = first + offset, last + offset, stop + offset
    follows = layout.in_pieces(h.unit, first, last, stop)
    if follows or layout.has_attached(h.unit, last, stop):
        return True
    pno = h.unit.page_number
    bbox = occurrence_bbox(h.unit, range(first, stop), fdoc[pno]) if pno in geoms else None
    if not bbox:
        return False
    # The line ends here for the text, but another block may start further on:
    # the next column, or a piece too far to be joined. Pushing would reach it.
    # With nothing to push and a wide blank, the text already stays inside it.
    gap, _room = geoms[pno].measure(bbox)
    near = layout.gap_after(h.unit, first, stop)
    if gap is None and near is None:
        return False
    # Either there is something to push, or surgery.py would see more room than
    # there is: it only knows the words that are exactly level.
    if follows is not None or gap is None or (near is not None and near < gap - 1.0):
        return True
    op = next(h.unit.ops[r.op_index] for r in h.unit.char_refs[first:last] if r)
    return gap < _GAP_EM_THRESHOLD * op.fsize * layout.unit_length(op)


def _laid_out(h: _Hit, target: str, made, fdoc, geoms, taken, fit: str,
              anchor: Optional[str]) -> Replacement:
    """A replacement on a line that is laid out again."""
    edits, refusal = made
    if not refusal and layout.clash(edits, taken):
        refusal = ("in the drawing order of this line, another replacement covers "
                   "the same place")
    pno = h.unit.page_number
    for e in edits:
        e.auto = fit == AUTO
        if pno in geoms:
            _choose_side(h.unit, e, fdoc[pno], geoms[pno])
    hangs_right = bool(edits) and edits[0].left
    return Replacement(
        unit_id=h.unit.unit_id, start=0, end=0, new_text=target, old_text=h.raw,
        anchor=anchor or ("right" if hangs_right else "left"), fit=fit,
        ident=h.ident, edits=edits, refusal=refusal)


def _page_middle(unit: ContentUnit, page) -> Optional[float]:
    """Middle of the page along a horizontal line, in the space of the stream."""
    m = _page_transform(page)
    if m is None or abs(m.a) < 1e-6 or abs(m.b) > 1e-6:
        return None
    return (page.rect.width / 2.0 - m.e) / m.a


def _choose_side(unit: ContentUnit, e: layout.LineEdit, page, geom: PageGeometry) -> None:
    """Which way a replacement grows, and how far it can."""
    e.near, e.free = space_on_line(unit, e, page, geom)
    lo, hi = layout.ink_extent(e)
    layout.turn(e)
    near, free = space_on_line(unit, e, page, geom)
    layout.turn(e)
    # Alone on its line, a text may be centred on the page.
    alone = layout.clearance(unit, e.line.axis, e.line.offset, e.em, lo, True) is None \
        and layout.clearance(unit, e.line.axis, e.line.offset, e.em, hi) is None
    how = layout.alignment(unit, e.line.axis, e.line.offset, lo, hi,
                           _page_middle(unit, page) if alone else None)
    if how == "center":
        e.centred, e.near, e.free = True, None if not e.tail else 0.0, 2.0 * min(e.free, free)
        return
    if e.line.rtl:
        return
    # It also hangs from the right when it is stuck against something on that
    # side with all the room on the other.
    short = hi - lo < 0.4 * max(1.0, geom.right_limit - min((w[0] for w in geom.words),
                                                            default=0.0))
    if how == "right" or (short and e.free < 1.5 * e.em and free > max(3.0 * e.em, e.free)):
        layout.turn(e)
        e.near, e.free = near, free


def _stretch_links(pdf: pikepdf.Pdf, unit: ContentUnit, reps: Sequence[Replacement]) -> None:
    """The clickable area of a link follows its text."""
    lines = {e.line.start: e for rep in reps for e in rep.edits or () if e.edges}
    if unit.kind != "page" or not lines:
        return
    try:
        for annot in pdf.pages[unit.page_number].obj.get("/Annots") or ():
            if str(annot.get("/Subtype")) != "/Link":
                continue
            x0, y0, x1, y1 = (float(v) for v in annot.Rect)
            for e in lines.values():
                if e.line.axis[0] < 0.999 or not min(y0, y1) < e.line.offset < max(y0, y1):
                    continue
                found = layout.moved_edges(e, min(x0, x1), max(x0, x1), 3.0)
                if found:
                    annot.Rect = pikepdf.Array([round(found[0], 3), y0, round(found[1], 3), y1])
                    if "/QuadPoints" in annot:
                        del annot["/QuadPoints"]        # the rectangle takes over
    except Exception:
        pass          # a malformed annotation is no reason to refuse the document


def _to_render(page, rect: Sequence[float]) -> Tuple[float, float, float, float]:
    r = (fitz.Rect(rect).normalize() * _page_transform(page)).normalize()
    return r.x0, r.y0, r.x1, r.y1


def _follow_links(targets, wanted: Sequence[Tuple[_Hit, str]],
                  results: Sequence[ReplacementResult],
                  boxes: Dict[str, List[float]], fdoc) -> List[dict]:
    """Changes the target of the links to the addresses that were replaced."""
    if not targets:
        return []
    done = {r.ident for r in results if r.ok}
    # A replacement may cover part of an address, and an address hold several of
    # them: each line is looked at as a whole.
    lines: List[list] = []                 # [unit, start, end, hits]
    for h, target in wanted:
        if h.ident not in done:
            continue
        parts = h.unit.view.segments(h.start, h.end)
        start, end = parts[0][0], parts[-1][1]
        if lines and lines[-1][0] is h.unit and start < lines[-1][2]:
            lines[-1][2] = max(lines[-1][2], end)
            lines[-1][3].append((h, target))
        else:
            lines.append([h.unit, start, end, [(h, target)]])

    swaps = []
    for unit, start, end, hits in lines:
        hits.sort(key=lambda t: t[0].start)
        for n, old, new in links.swaps_of(
                unit.view.text[start:end],
                [(h.start - start, h.end - start, target) for h, target in hits]):
            swaps.append(links.Swap(unit.page_number, boxes.get(hits[n][0].ident), old, new))
        for h, target in hits:
            # "old.com" replaced inside "me@old.com": the site has moved as well
            pair = [links.addresses(t.strip()) for t in (h.raw, target)]
            if all(len(p) == 1 and p[0][2].text == t.strip()
                   for p, t in zip(pair, (h.raw, target))):
                swaps.append(links.Swap(unit.page_number, None, pair[0][0][2], pair[1][0][2]))
    if not swaps:
        return []

    def text_under(link) -> str:
        if link.box is None:
            return ""
        page = fdoc[link.page]
        return page.get_textbox(fitz.Rect(link.box) * page.derotation_matrix)

    return links.update(targets, swaps, text_under)


def _to_repair(u, rep, r: ReplacementResult) -> List[Tuple[FontInfo, set]]:
    """Which font each missing character should be added to."""
    if rep.edits is None:
        _f, _inv, fi = _match_fonts(u, range(rep.start, rep.end))
        return [(fi, set(r.missing_glyphs))] if fi is not None else []
    out: Dict[str, Tuple[FontInfo, set]] = {}
    for fi, ch in r.repairs:
        out.setdefault(fi.objgen, (fi, set()))[1].add(ch)
    return list(out.values())


def _uploaded(fi, extra_font_paths) -> Optional[str]:
    return next((extra_font_paths[key] for key in (fi.display_name, fi.base_font)
                 if extra_font_paths and key in extra_font_paths), None)


def _can_repair(fi, chars, library, extra_font_paths, cache) -> Optional[str]:
    """Where the missing letters would come from, None if some have no source."""
    key = (fi.objgen, frozenset(chars))
    if key not in cache:
        names, left = [], sorted(chars)
        path = _uploaded(fi, extra_font_paths)
        while left:
            found = source_for(fi, left, library, path)
            if found is None:
                break
            font, name, _exact = found
            covered = font.getBestCmap() or {}
            font.close()
            names.append("uploaded font" if path else name)
            left, path = [ch for ch in left if ord(ch) not in covered], None
        cache[key] = None if left else ", ".join(dict.fromkeys(names))
    return cache[key]


def _repair_pass(pdf, unit_by_id, by_unit, font_cache, font_library,
                 extra_font_paths) -> List[dict]:
    """Gives the document the letters its fonts lack for the replacements."""
    needed: Dict[str, Tuple[FontInfo, set, set]] = {}         # font, letters, units
    for uid, reps in by_unit.items():
        u = unit_by_id[uid]
        for rep in reps:
            r = plan_replacement(u, rep)
            if r.ok or not r.missing_glyphs:
                continue
            for fi, chars in _to_repair(u, rep, r):
                _fi, letters, units = needed.setdefault(fi.objgen, (fi, set(), set()))
                letters.update(chars)
                units.add(uid)

    if not needed:
        return []

    objgen_to_obj = _index_font_objects(pdf)
    repairs: List[dict] = []
    for objgen, (fi, letters, units) in needed.items():
        wanted = sorted(letters)
        path = _uploaded(fi, extra_font_paths)
        added, sources, exact, reason = [], [], True, None

        # The best repair is in the font itself, which TrueType programs allow
        fobj = objgen_to_obj.get(objgen)
        if fobj is not None and fi.embedded and fi.font_file_key == "FontFile2":
            rr = repair_font(pdf, fobj, fi, wanted, library=font_library, source_path=path)
            added, reason = list(rr.added) if rr.ok else [], rr.reason
            if added:
                sources, exact = [rr.source_name], rr.exact_source

        # Otherwise in a font of its own, next to it
        left = [ch for ch in wanted if ch not in added]
        while left:
            found = source_for(fi, left, font_library, path)
            if found is None:
                break
            font, name, same = found
            try:
                loan, have = loanfont.build(pdf, fi, font, left, same, font_cache)
            except Exception as e:
                reason = "cannot build a font for the missing letters: %s" % e
                break
            finally:
                font.close()
            if loan is None or not all([loanfont.register(loan, unit_by_id[uid].resources)
                                        for uid in units]):
                break
            fi.loans.append(loan)
            added += have
            sources.append(name)
            exact = exact and same
            left, path = [ch for ch in left if ch not in have], None

        repairs.append({
            "font": fi.display_name, "requested": wanted, "ok": bool(added),
            "added": added, "source": ", ".join(dict.fromkeys(s for s in sources if s)) or None,
            "exact_source": exact and bool(added),
            "reason": "no source for: %s" % " ".join(left) if added and left
            else None if added else reason or "no source font for these letters",
        })
    return repairs


def _result_dict(r: ReplacementResult, page: int) -> dict:
    return {
        "id": r.ident, "page": page, "unit": r.unit_id,
        "old": r.old_text, "new": r.new_text,
        "strategy": r.strategy, "label": r.label, "ok": r.ok, "reason": r.reason,
        "fonts": r.font_names, "coverage": r.coverage, "missing": r.missing_glyphs,
        "width_old": r.width_old, "width_new": r.width_new,
        "width_delta": r.width_delta, "compensated": r.compensated,
        "fit_used": r.fit_used, "fit_reason": r.fit_reason,
        "scaled": r.scaled, "reflow": r.reflow, "overlap_risk": r.overlap_risk,
        "invisible": r.invisible_text, "shared": r.shared_xobject,
    }


def _index_font_objects(pdf: pikepdf.Pdf) -> Dict[str, object]:
    out: Dict[str, object] = {}
    seen_forms = set()

    def visit(res, depth=0):
        if res is None or depth > 6:
            return
        try:
            fonts = res.get("/Font")
            if fonts is not None:
                for _k, v in fonts.items():
                    try:
                        out["%d_%d" % v.objgen] = v
                    except Exception:
                        pass
            xo = res.get("/XObject")
            if xo is not None:
                for _k, v in xo.items():
                    try:
                        if str(v.get("/Subtype") or "") != "/Form":
                            continue
                        key = "%d_%d" % v.objgen
                        if key in seen_forms:
                            continue
                        seen_forms.add(key)
                        visit(v.get("/Resources"), depth + 1)
                    except Exception:
                        pass
        except Exception:
            pass

    for page in pdf.pages:
        try:
            visit(page.get("/Resources"))
        except Exception:
            continue
    return out
