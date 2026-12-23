"""
Loan fonts: letters for the fonts that cannot be repaired.

fontrepair.py adds a missing glyph to the embedded font itself, which is only
practical with TrueType programs. PostScript programs come in three formats, one
of them encrypted, and some fonts are not embedded at all. For those a small new
font is added to the document, holding nothing but the missing letters, drawn
from the same source font at the same height. The layout then borrows from it,
in the middle of a word if need be, as it already borrows digits from a neighbour.

The document gains one font per incomplete font, of a few hundred bytes a letter.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import pikepdf

from .fonts import FontInfo, analyze_font
from .program import program_of

_UPEM = 2048
# A substitute is brought to the height of the letters around it, within reason
_SCALE_MIN, _SCALE_MAX = 0.85, 1.18


@dataclass
class Loan:
    """A lender in the sense of layout.py: a font, and its name in the resources."""

    font: FontInfo
    font_key: str
    obj: object
    text: str = ""            # draws nothing on the page yet


def _heights(tt) -> Tuple[float, float]:
    """(capitals, lowercase) of a source font, in thousandths of an em."""
    upem = float(tt["head"].unitsPerEm)
    out = []
    glyphs, cmap = tt.getGlyphSet(), tt.getBestCmap() or {}
    from fontTools.pens.boundsPen import BoundsPen
    for ch in "Hx":
        top = 0.0
        if ord(ch) in cmap:
            pen = BoundsPen(glyphs)
            glyphs[cmap[ord(ch)]].draw(pen)
            top = pen.bounds[3] / upem * 1000.0 if pen.bounds else 0.0
        out.append(top)
    return out[0], out[1]


def fitting_scales(fi: FontInfo, tt) -> Tuple[float, float]:
    """
    How much to enlarge a substitute for its letters to match those of `fi`:
    (capitals and digits, lowercase).
    """
    caps, lower = _heights(tt)
    drawn = program_of(fi)
    big = (drawn.height("HTEILF") or fi.cap_height, caps)
    small = (drawn.height("xzvw") or fi.x_height, lower)
    scales = [min(_SCALE_MAX, max(_SCALE_MIN, a / b)) if a > 100 and b > 100 else None
              for a, b in (big, small)]
    return scales[0] or scales[1] or 1.0, scales[1] or scales[0] or 1.0


def outline(glyphs, name: str, scale: float, cubic: bool):
    """A glyph as TrueType wants it, whatever the format it comes from."""
    from fontTools.pens.cu2quPen import Cu2QuPen
    from fontTools.pens.recordingPen import DecomposingRecordingPen
    from fontTools.pens.transformPen import TransformPen
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    record = DecomposingRecordingPen(glyphs)
    glyphs[name].draw(record)
    pen = TTGlyphPen(None)
    # PostScript outlines are cubic and turn the other way round
    target = Cu2QuPen(pen, max_err=1.0, reverse_direction=True) if cubic else pen
    record.replay(TransformPen(target, (scale, 0, 0, scale, 0, 0)))
    return pen.glyph()


def build(pdf: pikepdf.Pdf, fi: FontInfo, tt, chars: Sequence[str], exact: bool,
          cache: Dict[str, FontInfo]) -> Tuple[Optional[Loan], List[str]]:
    """
    A font holding `chars`, drawn from the open source font `tt`, to complete
    `fi`. Returns it with the characters it has, None if the source has none.
    """
    from fontTools.fontBuilder import FontBuilder
    from .fontrepair import _build_tounicode

    cmap, glyphs = tt.getBestCmap() or {}, tt.getGlyphSet()
    have = [ch for ch in dict.fromkeys(chars) if ord(ch) in cmap]
    if not have:
        return None, []
    big, small = (1.0, 1.0) if exact else fitting_scales(fi, tt)
    unit = _UPEM / float(tt["head"].unitsPerEm)
    cubic = "glyf" not in tt

    order, outlines, metrics = [".notdef"], {".notdef": _blank()}, {".notdef": (_UPEM // 2, 0)}
    for ch in have:
        name = "uni%04X" % ord(ch) if ord(ch) <= 0xFFFF else "u%X" % ord(ch)
        source = cmap[ord(ch)]
        k = unit * (small if ch.islower() else big)
        glyph = outline(glyphs, source, k, cubic)
        order.append(name)
        outlines[name] = glyph
        metrics[name] = (int(round(glyphs[source].width * k)), 0)

    fb = FontBuilder(_UPEM, isTTF=True)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap({ord(ch): name for ch, name in zip(have, order[1:])})
    fb.setupGlyf(outlines)
    table = fb.font["glyf"]
    for name in order:
        glyph = table[name]
        glyph.recalcBounds(table)
        metrics[name] = (metrics[name][0], getattr(glyph, "xMin", 0) or 0)
    fb.setupHorizontalMetrics(metrics)
    top, bottom = int(0.9 * _UPEM), -int(0.25 * _UPEM)
    fb.setupHorizontalHeader(ascent=top, descent=bottom)
    family = "".join(c for c in (fi.display_name or "Loan") if c.isalnum() or c == "-")[:50]
    fb.setupNameTable({"familyName": family, "styleName": "Regular", "psName": family})
    fb.setupOS2(sTypoAscender=top, sTypoDescender=bottom, usWinAscent=top, usWinDescent=-bottom)
    fb.setupPost(keepGlyphNames=False)
    out = io.BytesIO()
    fb.save(out)
    program = out.getvalue()

    # A tag of its own: it is a subset, and not the one already in the document
    digest = hashlib.sha256(program).digest()
    tag = "".join(chr(65 + b % 26) for b in digest[:6])
    name = pikepdf.Name("/%s+%s" % (tag, family))
    widths = [round(metrics[g][0] * 1000.0 / _UPEM, 3) for g in order]
    stream = pdf.make_stream(program)
    stream["/Length1"] = len(program)
    descriptor = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name("/FontDescriptor"), FontName=name, Flags=4,
        FontBBox=pikepdf.Array([-200, -300, 1200, 1100]), ItalicAngle=0,
        Ascent=900, Descent=-250, CapHeight=int(fi.cap_height or 700), StemV=80,
        FontFile2=stream))
    descendant = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name("/Font"), Subtype=pikepdf.Name("/CIDFontType2"), BaseFont=name,
        CIDSystemInfo=pikepdf.Dictionary(Registry=pikepdf.String("Adobe"),
                                         Ordering=pikepdf.String("Identity"), Supplement=0),
        FontDescriptor=descriptor, CIDToGIDMap=pikepdf.Name("/Identity"),
        DW=1000, W=pikepdf.Array([0, pikepdf.Array(widths)])))
    font = pdf.make_indirect(pikepdf.Dictionary(
        Type=pikepdf.Name("/Font"), Subtype=pikepdf.Name("/Type0"), BaseFont=name,
        Encoding=pikepdf.Name("/Identity-H"), DescendantFonts=pikepdf.Array([descendant]),
        ToUnicode=pdf.make_stream(_build_tounicode({i + 1: ch for i, ch in enumerate(have)}))))

    info = analyze_font(tag, font, cache)
    # Blanks have no outline, and would pass for missing
    info.repaired_codes.update(range(1, len(order)))
    return Loan(info, "/Loan" + tag, font), have


def _blank():
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    return TTGlyphPen(None).glyph()


def register(loan: Loan, resources) -> bool:
    """Makes the font available to a page or a form."""
    try:
        fonts = resources.get("/Font")
        if fonts is None:
            resources["/Font"] = pikepdf.Dictionary()
            fonts = resources["/Font"]
        fonts[loan.font_key] = loan.obj
        return True
    except Exception:
        return False
