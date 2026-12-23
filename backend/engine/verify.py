"""
Verification by pixel comparison.

A promise of fidelity that nobody measures is not a promise. After surgery, we
render the original and the result under exactly the same conditions, we mask
the regions that are *supposed* to change, and we look at what is left.

What is left must be nothing. If it is not, we moved something we were not
supposed to move, and we say so instead of letting the user find out.

The result is a per-page integrity score, plus a readable difference image:
green = expected modification region, red = unexplained drift.
"""

from __future__ import annotations

import io
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import fitz
import numpy as np

# Tolerance on the value of a pixel: the render engine's antialiasing is not
# perfectly deterministic from one file to the next (object order, matrix
# rounding). Below this, pixels are considered identical.
PIXEL_TOLERANCE = 12

# Dilation of the expected modification regions, in render pixels. A new glyph
# can spill over by a few pixels (descenders, accents).
MASK_PADDING = 4

# Below this number of pixels per million, the discrepancy is rasterisation
# noise and not a shift of content. On an A4 page rendered at 110 dpi, that
# amounts to fewer than thirty isolated pixels.
NEGLIGIBLE_PPM = 30.0


@dataclass
class PageVerdict:
    page: int
    width: int
    height: int
    total_pixels: int
    changed_pixels: int              # every pixel that differs
    expected_pixels: int             # those inside the modification regions
    unexpected_pixels: int           # those outside -> what must be zero
    max_delta_outside: int
    integrity: float                 # 1.0 = perfect
    boxes: List[List[float]] = field(default_factory=list)
    text_still: bool = False         # see _text_still

    @property
    def clean(self) -> bool:
        return self.unexpected_pixels == 0

    @property
    def severity(self) -> str:
        """
        Three levels rather than a boolean.

        A render is not perfectly deterministic: shifting a piece of text by a
        thousandth of a point is enough to flip a few antialiasing pixels at
        the edge of a region. Mistaking those few pixels for a real shift of
        content would make the verdict useless on large documents — and above
        all, it would cry wolf.
        """
        if self.unexpected_pixels == 0:
            return "exact"
        ppm = self.unexpected_pixels / max(1, self.total_pixels) * 1e6
        if ppm < NEGLIGIBLE_PPM and self.unexpected_pixels < 400:
            return "negligible"
        return "negligible" if self.text_still else "drift"

    def to_dict(self) -> dict:
        return {
            "page": self.page,
            "severity": self.severity,
            "changed_pixels": self.changed_pixels,
            "expected_pixels": self.expected_pixels,
            "unexpected_pixels": self.unexpected_pixels,
            "max_delta_outside": int(self.max_delta_outside),
            "integrity": round(self.integrity, 6),
            "clean": self.clean,
            "ratio_ppm": round(self.unexpected_pixels / max(1, self.total_pixels) * 1e6, 2),
        }


@dataclass
class VerifyReport:
    pages: List[PageVerdict] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def clean(self) -> bool:
        return not self.error and all(p.clean for p in self.pages)

    @property
    def severity(self) -> str:
        if self.error:
            return "drift"
        levels = [p.severity for p in self.pages]
        if any(l == "drift" for l in levels):
            return "drift"
        if any(l == "negligible" for l in levels):
            return "negligible"
        return "exact"

    @property
    def acceptable(self) -> bool:
        """True as long as no content has moved perceptibly."""
        return self.severity != "drift"

    @property
    def integrity(self) -> float:
        if not self.pages:
            return 1.0
        return min(p.integrity for p in self.pages)

    @property
    def unexpected_total(self) -> int:
        return sum(p.unexpected_pixels for p in self.pages)

    def to_dict(self) -> dict:
        return {
            "clean": self.clean,
            "severity": self.severity,
            "acceptable": self.acceptable,
            "pages_drifting": sum(1 for p in self.pages if p.severity == "drift"),
            "integrity": round(self.integrity, 6),
            "unexpected_total": self.unexpected_total,
            "error": self.error,
            "pages": [p.to_dict() for p in self.pages],
        }


# --------------------------------------------------------------------------
# Blank box detection
# --------------------------------------------------------------------------


# Characters for which the absence of any drawing is perfectly normal.
_BLANKS = frozenset({0x20, 0x09, 0x0A, 0x0D, 0xA0, 0x200B, 0x200C, 0x200D,
                     0x2060, 0xFEFF, 0x00AD})


def find_notdef(pdf_bytes: bytes) -> List[dict]:
    """
    Lists the characters that produce no drawing at all — the blank boxes.

    This is the blind spot of pixel verification: an undrawn character appears
    *exactly* where a change is expected, hence inside the mask. It structurally
    cannot be seen by an image comparison. So a second proof is needed, of a
    different nature.

    Two signatures, because render engines do not all react the same way:

    - the glyph id is 0, that is `.notdef` by definition — some fonts draw a
      rectangle for it, hence the "blank box";
    - the id is positive but the glyph does not exist in the font: MuPDF then
      draws nothing at all and returns a zero-width box.

    The second case is the more insidious one: nothing on screen, no error, and
    the text stays perfectly extractable. That is exactly what happens when an
    embedded font declares more characters than it draws.

    Trap to avoid: a **negative** id signals the continuation of a ligature. An
    "fi" is a single glyph covering two characters, so the second one is
    legitimately without a drawing of its own. Counting those would make the
    detector scream on any TeX document — 556 false positives on the Nettle
    manual.
    """
    out: List[dict] = []
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception:
        return out
    try:
        for pno in range(doc.page_count):
            try:
                spans = doc[pno].get_texttrace() or []
            except Exception:
                continue
            for sp in spans:
                font = sp.get("font") or "?"
                for ch in sp.get("chars", ()):
                    try:
                        code, gid = int(ch[0]), int(ch[1])
                        bbox = list(ch[3]) if len(ch) > 3 and ch[3] else None
                    except Exception:
                        continue
                    if code in _BLANKS or gid < 0:
                        continue
                    blank = bbox is not None and (
                        abs(bbox[2] - bbox[0]) < 0.01 or abs(bbox[3] - bbox[1]) < 0.01)
                    if gid != 0 and not blank:
                        continue
                    out.append({
                        "page": pno, "font": font,
                        "char": chr(code) if 32 < code < 0x110000 else "?",
                        "gid": gid,
                        "cause": "notdef" if gid == 0 else "missing glyph",
                        "bbox": [round(v, 2) for v in bbox] if bbox else None,
                    })
    finally:
        doc.close()
    return out


def _key(e: dict) -> tuple:
    # Deliberately without coordinates: a replacement in "push" mode shifts
    # everything that follows on the line, and a pre-existing blank box would
    # then change position, hence key, and would pass for a new one.
    return (e["page"], e["char"], e["font"])


def new_notdef(before_bytes: bytes, after_bytes: bytes) -> List[dict]:
    """Blank boxes that *appeared*: many documents already contain some."""
    was: Dict[tuple, int] = {}
    for e in find_notdef(before_bytes):
        was[_key(e)] = was.get(_key(e), 0) + 1
    out: List[dict] = []
    seen: Dict[tuple, int] = {}
    for e in find_notdef(after_bytes):
        k = _key(e)
        seen[k] = seen.get(k, 0) + 1
        if seen[k] > was.get(k, 0):
            out.append(e)
    return out


def render_page(doc: fitz.Document, page_number: int, dpi: int = 110,
                gray: bool = False) -> np.ndarray:
    page = doc[page_number]
    cs = fitz.csGRAY if gray else fitz.csRGB
    pix = page.get_pixmap(dpi=dpi, colorspace=cs, alpha=False, annots=True)
    arr = np.frombuffer(pix.samples, dtype=np.uint8)
    return arr.reshape(pix.height, pix.width, pix.n)


def render_png(doc: fitz.Document, page_number: int, dpi: int = 110) -> bytes:
    page = doc[page_number]
    return page.get_pixmap(dpi=dpi, alpha=False, annots=True).tobytes("png")


def _dilate(mask: np.ndarray, radius: int) -> np.ndarray:
    """Separable binary dilation, with no dependency on scipy."""
    if radius <= 0:
        return mask
    out = mask.copy()
    for _ in range(radius):
        shifted = out.copy()
        shifted[1:, :] |= out[:-1, :]
        shifted[:-1, :] |= out[1:, :]
        shifted[:, 1:] |= out[:, :-1]
        shifted[:, :-1] |= out[:, 1:]
        out = shifted
    return out


def _boxes_to_mask(boxes: Sequence[Sequence[float]], shape: Tuple[int, int],
                   sx: float, sy: float) -> np.ndarray:
    """
    Rasterises the expected regions.

    The scale is derived from the real dimensions of the image, not from
    dpi/72: the pixmap is rounded to the integer, and that lost fraction of a
    pixel was enough to push a few border pixels out of the mask at certain
    resolutions — a false drift positive, very confusing on a report that
    promises to be exact.
    """
    h, w = shape
    mask = np.zeros((h, w), dtype=bool)
    for b in boxes:
        x0, x1 = b[0] * sx, b[2] * sx
        y0, y1 = b[1] * sy, b[3] * sy
        i0 = max(0, int(np.floor(y0)) - MASK_PADDING)
        i1 = min(h, int(np.ceil(y1)) + MASK_PADDING + 1)
        j0 = max(0, int(np.floor(x0)) - MASK_PADDING)
        j1 = min(w, int(np.ceil(x1)) + MASK_PADDING + 1)
        if i1 > i0 and j1 > j0:
            mask[i0:i1, j0:j1] = True
    return mask


def _page_scale(doc: fitz.Document, page_number: int,
                shape: Tuple[int, int]) -> Tuple[float, float]:
    try:
        r = doc[page_number].rect
        if r.width > 0 and r.height > 0:
            return shape[1] / r.width, shape[0] / r.height
    except Exception:
        pass
    return 1.0, 1.0


def search_rects(page, needle: str) -> List[List[float]]:
    """
    Rectangles of a string on a page, expressed in the space of the *render*.

    A subtlety that costs dearly if ignored: on a rotated page, `search_for`
    answers in the unrotated frame (the MediaBox) whereas `get_pixmap` draws in
    the rotated frame. Without the rotation matrix, the verification mask and
    the highlights land somewhere else — and the integrity check reports a
    drift that does not exist.
    """
    out: List[List[float]] = []
    try:
        rects = page.search_for(needle, quads=False)
    except Exception:
        return out
    try:
        m = page.rotation_matrix
    except Exception:
        m = None
    for r in rects:
        rr = (r * m) if m is not None else r
        out.append([min(rr.x0, rr.x1), min(rr.y0, rr.y1),
                    max(rr.x0, rr.x1), max(rr.y0, rr.y1)])
    return out


def collect_boxes(doc: fitz.Document, page_number: int,
                  needles: Sequence[str]) -> List[List[float]]:
    """Rectangles of the searched strings on a page, in render points."""
    out: List[List[float]] = []
    try:
        page = doc[page_number]
    except Exception:
        return out
    seen = set()
    for needle in needles:
        n = (needle or "").strip()
        if not n or n in seen:
            continue
        seen.add(n)
        out.extend(search_rects(page, n))
    return out


# Below this, in points, a glyph has not moved: MuPDF rounds the widths of a font
# to the thousandth of an em, which adds up to a hundredth of a point after a
# replacement and is enough to redraw the edges of the letters that follow.
_STILL_PT = 0.05


def _text_still(before: fitz.Document, after: fitz.Document, page_number: int,
                boxes: Sequence[Sequence[float]], outside: np.ndarray,
                sx: float, sy: float) -> bool:
    """
    Are the pixels that differ outside the expected regions only the edges of
    letters that did not move? Every glyph out there must have its twin at the
    same place, and no pixel may differ away from a glyph.
    """
    def glyphs(doc):
        page = doc[page_number]
        m = page.rotation_matrix
        out = []
        for span in page.get_texttrace():
            if span.get("type") == 3:
                continue
            for cp, _gid, origin, box in span["chars"]:
                p, r = fitz.Point(origin) * m, fitz.Rect(box) * m
                out.append((cp, p.x, p.y, (r.x0, r.y0, r.x1, r.y1)))
        return out

    def expected(g):
        x, y = (g[3][0] + g[3][2]) / 2.0, (g[3][1] + g[3][3]) / 2.0
        return any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in boxes)

    def twins(some, others):
        places: Dict[tuple, list] = {}
        for cp, x, y, _r in others:
            places.setdefault((cp, int(x), int(y)), []).append((x, y))
        for g in some:
            cp, x, y, _r = g
            if not any(abs(x - u) < _STILL_PT and abs(y - v) < _STILL_PT
                       for i in {int(x - _STILL_PT), int(x + _STILL_PT)}
                       for j in {int(y - _STILL_PT), int(y + _STILL_PT)}
                       for u, v in places.get((cp, i, j), ())) and not expected(g):
                return False
        return True

    a, b = glyphs(before), glyphs(after)
    if not twins(a, b) or not twins(b, a):
        return False
    return not (outside & ~_boxes_to_mask([g[3] for g in a], outside.shape, sx, sy)).any()


def compare_pages(before: fitz.Document, after: fitz.Document,
                  page_number: int, boxes_pt: Sequence[Sequence[float]],
                  dpi: int = 110) -> PageVerdict:
    a = render_page(before, page_number, dpi=dpi, gray=True)[:, :, 0].astype(np.int16)
    b = render_page(after, page_number, dpi=dpi, gray=True)[:, :, 0].astype(np.int16)

    if a.shape != b.shape:
        h = min(a.shape[0], b.shape[0])
        w = min(a.shape[1], b.shape[1])
        a, b = a[:h, :w], b[:h, :w]

    diff = np.abs(a - b)
    changed = diff > PIXEL_TOLERANCE

    sx, sy = _page_scale(before, page_number, a.shape)
    mask = _dilate(_boxes_to_mask(boxes_pt, a.shape, sx, sy), 1)

    inside = changed & mask
    outside = changed & ~mask

    n_out = int(outside.sum())
    total = int(a.size)
    max_out = int(diff[outside].max()) if n_out else 0

    verdict = PageVerdict(
        page=page_number,
        width=a.shape[1], height=a.shape[0], total_pixels=total,
        changed_pixels=int(changed.sum()),
        expected_pixels=int(inside.sum()),
        unexpected_pixels=n_out,
        max_delta_outside=max_out,
        integrity=1.0 - (n_out / total),
        boxes=[list(b) for b in boxes_pt],
    )
    if verdict.severity == "drift":
        verdict.text_still = _text_still(before, after, page_number, boxes_pt,
                                         outside, sx, sy)
    return verdict


def diff_image(before: fitz.Document, after: fitz.Document, page_number: int,
               boxes_pt: Sequence[Sequence[float]], dpi: int = 110,
               overlaps_pt: Sequence[Sequence[float]] = ()) -> bytes:
    """
    Control image: the document in pale grey, the expected modifications in
    green, any unexpected drift in bright red, and a red frame around text drawn
    over other text.
    """
    a = render_page(before, page_number, dpi=dpi, gray=True)[:, :, 0].astype(np.int16)
    b = render_page(after, page_number, dpi=dpi, gray=True)[:, :, 0].astype(np.int16)
    if a.shape != b.shape:
        h = min(a.shape[0], b.shape[0]); w = min(a.shape[1], b.shape[1])
        a, b = a[:h, :w], b[:h, :w]

    diff = np.abs(a - b)
    changed = diff > PIXEL_TOLERANCE
    sx, sy = _page_scale(before, page_number, a.shape)
    mask = _dilate(_boxes_to_mask(boxes_pt, a.shape, sx, sy), 1)

    # background: the result, lightened so the highlights stand out
    base = (b * 0.35 + 255 * 0.65).astype(np.uint8)
    rgb = np.dstack([base, base, base])

    inside = _dilate(changed & mask, 1)
    outside = _dilate(changed & ~mask, 2)

    rgb[inside] = np.array([16, 160, 88], dtype=np.uint8)
    rgb[outside] = np.array([220, 38, 38], dtype=np.uint8)
    for box in overlaps_pt:
        area = _boxes_to_mask([box], a.shape, sx, sy)
        rgb[area & _dilate(~area, 2)] = np.array([220, 38, 38], dtype=np.uint8)

    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def verify_documents(before_bytes: bytes, after_bytes: bytes,
                     page_boxes: Dict[int, List[List[float]]],
                     dpi: int = 110) -> VerifyReport:
    """Compare two documents page by page, on the pages actually touched."""
    report = VerifyReport()
    try:
        before = fitz.open(stream=before_bytes, filetype="pdf")
        after = fitz.open(stream=after_bytes, filetype="pdf")
    except Exception as e:
        report.error = "cannot open: %s" % e
        return report

    try:
        if before.page_count != after.page_count:
            report.error = "the page count changed (%d -> %d)" % (
                before.page_count, after.page_count)
            return report
        for pno in sorted(page_boxes.keys()):
            if not 0 <= pno < before.page_count:
                continue
            try:
                report.pages.append(
                    compare_pages(before, after, pno, page_boxes[pno], dpi=dpi))
            except Exception as e:
                report.error = "page %d: %s" % (pno + 1, e)
    finally:
        before.close()
        after.close()
    return report


def new_outside_page(before_bytes: bytes, after_bytes: bytes) -> int:
    """Count newly clipped visible glyphs, including those hidden by the crop.

    Pixel masks cannot detect text drawn outside the page. Compare glyph
    traces independently, ignoring clipping already present in the source.
    """
    from collections import Counter

    def clipped(raw):
        counts = Counter()
        with fitz.open(stream=raw, filetype="pdf") as doc:
            for pno, page in enumerate(doc):
                bounds = page.rect * page.derotation_matrix
                for span in page.get_texttrace():
                    if span.get("type") == 3 or span.get("opacity", 1) == 0:
                        continue
                    for cp, gid, origin, box in span["chars"]:
                        if cp <= 32 or gid <= 0:
                            continue
                        if (box[0] < bounds.x0 - .5 or box[1] < bounds.y0 - .5
                                or box[2] > bounds.x1 + .5 or box[3] > bounds.y1 + .5):
                            counts[(pno, cp, span.get("font", ""))] += 1
        return counts

    return sum((clipped(after_bytes) - clipped(before_bytes)).values())


# --------------------------------------------------------------------------
# Text drawn over other text
# --------------------------------------------------------------------------

# Two glyphs collide when they share this much of the narrower one, and lie at
# the same height. Kerning goes up to a third of a letter; between two glyphs of
# one string, where it applies, we ask for a little more.
_COLLISION, _COLLISION_SAME_RUN, _SAME_HEIGHT = 0.45, 0.6, 0.6
# From this share on, a glyph of the source counts as already covered.
_TOUCHED = 0.15

# A letter printed twice this close (in ems) is a simulated bold or a shadow.
_TWIN_EM = 0.15

# Text is often written over a row of these, on purpose: forms, summaries.
_LEADERS = frozenset(map(ord, "_.-\u2010\u2013\u2014\u00b7\u2026"))


@dataclass
class _Glyph:
    cp: int
    font: str
    size: float
    lo: float                 # along the text
    hi: float
    top: float                # across it
    bottom: float
    axis: str                 # "h" | "v"
    run: Tuple[int, int]      # (span, rank): neighbours of one string follow

    def near(self, other: "_Glyph", tol: float) -> bool:
        return self.cp == other.cp and self.axis == other.axis \
            and abs(self.lo - other.lo) < tol and abs(self.top - other.top) < tol


def _visible_glyphs(page) -> List[_Glyph]:
    out: List[_Glyph] = []
    for n, span in enumerate(page.get_texttrace() or []):
        if span.get("type") == 3 or span.get("opacity", 1) == 0:
            continue
        dx, dy = span["dir"]
        axis = "h" if abs(dx) > 0.999 else "v" if abs(dy) > 0.999 else ""
        if not axis:
            continue              # slanted: a box says nothing about a collision
        chars = span["chars"]
        for i, (cp, gid, _origin, box) in enumerate(chars):
            if cp <= 32 or gid < 0 or unicodedata.category(chr(cp)) in ("Mn", "Cf", "Zs"):
                continue
            if cp in _LEADERS and any(c[0] == cp for c in chars[max(0, i - 2):i]
                                      + chars[i + 1:i + 3]):
                continue
            lo, hi, top, bottom = (box[0], box[2], box[1], box[3]) if axis == "h" \
                else (box[1], box[3], box[0], box[2])
            if hi - lo > 0.01 and bottom - top > 0.01:
                out.append(_Glyph(cp, span.get("font") or "?", span.get("size") or 0.0,
                                  lo, hi, top, bottom, axis, (n, i)))
    return out


def _follow(a: _Glyph, b: _Glyph) -> bool:
    """Neighbours in one string: the cursor put them there, kerning included."""
    return a.run[0] == b.run[0] and abs(a.run[1] - b.run[1]) == 1


def _collisions(glyphs: List[_Glyph]) -> List[Tuple[_Glyph, _Glyph, float]]:
    """
    Pairs of glyphs that share some room, the leftmost first, and how much: 1.0
    is where it becomes a collision.
    """
    # Rows of a few points, so as to compare a letter with its own line only.
    rows: Dict[tuple, List[_Glyph]] = {}
    for g in glyphs:
        for row in range(int(g.top // 8), int(g.bottom // 8) + 1):
            rows.setdefault((g.axis, row), []).append(g)

    found: Dict[tuple, Tuple[_Glyph, _Glyph, float]] = {}
    ghosts = set()
    for row in rows.values():
        row.sort(key=lambda g: (g.lo, g.run))
        open_: List[_Glyph] = []
        for g in row:
            open_ = [o for o in open_ if o.hi > g.lo]
            if g.run in ghosts or any(g.near(o, _TWIN_EM * g.size) for o in open_):
                ghosts.add(g.run)
                continue
            for o in open_:
                shared = min(o.hi, g.hi) - g.lo
                narrow = min(o.hi - o.lo, g.hi - g.lo)
                height = min(o.bottom, g.bottom) - max(o.top, g.top)
                if shared > _TOUCHED * narrow \
                        and height > _SAME_HEIGHT * min(o.bottom - o.top, g.bottom - g.top):
                    limit = _COLLISION_SAME_RUN if _follow(o, g) else _COLLISION
                    found[(o.run, g.run)] = (o, g, shared / narrow / limit)
            open_.append(g)
    return [p for p in found.values()
            if p[0].run not in ghosts and p[1].run not in ghosts]


def new_overlaps(before_bytes: bytes, after_bytes: bytes,
                 pages: Sequence[int]) -> List[dict]:
    """
    Places where text is drawn over other text and was not before.

    The third blind spot of pixel comparison: a replacement that runs into what
    follows does it inside the mask, since the rest of the line is expected to
    change. Boxes are compared instead.

    Many documents overlap text on purpose, so what the source already does is
    left alone: pairs it contains, wherever they have moved, and glyphs that
    were already covered and have stayed in place (a watermark, a text hidden
    under its correction).
    """
    from collections import Counter

    out: List[dict] = []
    before = fitz.open(stream=before_bytes, filetype="pdf")
    after = fitz.open(stream=after_bytes, filetype="pdf")
    try:
        for pno in pages:
            now = [(a, b) for a, b, share in _collisions(_visible_glyphs(after[pno]))
                   if share > 1.0]
            if not now:
                continue
            source = _visible_glyphs(before[pno])
            was = _collisions(source)
            # A little margin: a pair right on the limit must not look new.
            known = Counter((a.cp, b.cp, a.font, b.font) for a, b, share in was
                            if share > 0.8)
            tight = set()         # fonts whose own letters overlap, by design
            hidden = set()
            for a, b, share in was:
                if not _follow(a, b):
                    hidden.update((a.run, b.run))
                elif share > 0.8:
                    tight.add(a.font)
            # A string covered here and there is covered as a whole: the letters
            # that show were only lucky to face a space.
            length = Counter(g.run[0] for g in source)
            layered = {n for n, c in Counter(run[0] for run in hidden).items()
                       if c >= length[n] / 4.0}
            covered: Dict[int, List[_Glyph]] = {}
            for g in source:
                if g.run in hidden or g.run[0] in layered:
                    covered.setdefault(g.cp, []).append(g)

            fresh = []
            for a, b in now:
                key = (a.cp, b.cp, a.font, b.font)
                if known[key] > 0:
                    known[key] -= 1
                elif _follow(a, b) and a.font in tight:
                    continue
                elif not any(g.near(o, _STILL_PT) for g in (a, b)
                             for o in covered.get(g.cp, ())):
                    fresh.append((a, b))

            m = after[pno].rotation_matrix
            for group in _incidents(fresh):
                lo, hi = min(g.lo for g in group), max(g.hi for g in group)
                top, bottom = min(g.top for g in group), max(g.bottom for g in group)
                r = fitz.Rect(lo, top, hi, bottom) if group[0].axis == "h" \
                    else fitz.Rect(top, lo, bottom, hi)
                r = (r * m).normalize()
                out.append({"page": pno, "glyphs": len(group),
                            "bbox": [round(v, 2) for v in r]})
    finally:
        before.close()
        after.close()
    return out


def _incidents(pairs: List[Tuple[_Glyph, _Glyph]]) -> List[List[_Glyph]]:
    """Colliding pairs side by side on a line are one and the same accident."""
    groups: List[List[_Glyph]] = []
    for a, b in sorted(pairs, key=lambda p: (p[0].axis, p[0].lo)):
        for group in groups:
            last = group[-1]
            if last.axis == a.axis and a.lo - max(g.hi for g in group) < a.size \
                    and min(last.bottom, a.bottom) > max(last.top, a.top):
                group += [a, b]
                break
        else:
            groups.append([a, b])
    return groups
