"""
Looks at the letters an embedded font actually draws.

A substitute has to resemble the original, and names say little: "Charis SIL" has
serifs, "ABCDEF+F3" could be anything. The outlines do not lie, whatever the
format of the program: TrueType, bare CFF or encrypted Type 1.
"""

from __future__ import annotations

import io
import re
from typing import Dict, Optional, Tuple

# Width and height of the outline, and length of what it lays on the baseline, in
# 1/1000 em
Shape = Tuple[float, float, float]

# A bare stem is narrow. From this share of its height on, it stands on serifs.
_STEMS = {"l": 0.28, "i": 0.28, "I": 0.34}
# The feet of these take most of their width with serifs, half at most without
_FEET, _FEET_SHARE = "nmhH", 0.62
_STYLE = re.compile(r"[-, ]?(bold|black|heavy|semi|demi|light|thin|medium|regular|roman|book|"
                    r"ital|obli|regu|medi).*$", re.I)


class Program:
    """The embedded program of a font, opened on first use."""

    def __init__(self, fi):
        self.fi = fi
        self._ready = False
        self._glyphs = None
        self._names: Dict[int, str] = {}         # code -> glyph name
        self._unit = 1.0                         # to 1/1000 em
        self._shapes: Dict[str, Optional[Shape]] = {}

    # -- opening -----------------------------------------------------------

    def _open(self) -> None:
        self._ready = True
        try:
            font = self.fi.font_obj
            holder = font.DescendantFonts[0] if "/DescendantFonts" in font else font
            descriptor = holder.FontDescriptor
            kind = self.fi.font_file_key
            data = bytes(descriptor["/" + kind].read_bytes())
            if kind == "FontFile":
                self._open_type1(data)
            elif kind == "FontFile3" and str(descriptor.FontFile3.get("/Subtype")) != "/OpenType":
                self._open_cff(data)
            else:
                self._open_sfnt(data)
        except Exception:
            self._glyphs = None

    def _open_type1(self, data: bytes) -> None:
        from fontTools.t1Lib import T1Font
        font = T1Font.__new__(T1Font)
        font.data, font.encoding = data, "ascii"
        self._glyphs = font.getGlyphSet()
        self._unit = 1000.0 * float(font.font.get("FontMatrix", [0.001])[0])

    def _open_cff(self, data: bytes) -> None:
        from fontTools.cffLib import CFFFontSet
        fonts = CFFFontSet()
        fonts.decompile(io.BytesIO(data), None)
        top = fonts[0]
        self._glyphs = top.CharStrings
        matrices = [getattr(top, "FontMatrix", None)] if "FontMatrix" in top.rawDict else []
        matrices += [fd.FontMatrix for fd in getattr(top, "FDArray", None) or ()
                     if "FontMatrix" in fd.rawDict]
        self._unit = 1000.0
        for matrix in matrices or [[0.001]]:
            self._unit *= float(matrix[0])
            if len(matrices) > 1 and self._unit < 1.0:
                break                 # one matrix a face: the first is enough
        if self.fi.code_len == 2:
            for gid, name in enumerate(top.charset):
                cid = int(name[3:]) if name.startswith("cid") else gid
                self._names[cid] = name

    def _open_sfnt(self, data: bytes) -> None:
        from fontTools.ttLib import TTFont
        font = TTFont(io.BytesIO(data), fontNumber=0, ignoreDecompileErrors=True)
        self._glyphs = font.getGlyphSet()
        self._unit = 1000.0 / float(font["head"].unitsPerEm)
        order = font.getGlyphOrder()
        table = self.fi.cid_to_gid
        for code in set(self.fi.to_unicode) if self.fi.code_len == 2 else ():
            gid = code if table is None else int.from_bytes(table[2 * code:2 * code + 2], "big")
            if 0 < gid < len(order):
                self._names[code] = order[gid]

    # -- reading -----------------------------------------------------------

    def shape(self, ch: str) -> Optional[Shape]:
        if ch not in self._shapes:
            self._shapes[ch] = self._measure(ch)
        return self._shapes[ch]

    def _measure(self, ch: str) -> Optional[Shape]:
        if not self._ready:
            self._open()
        if self._glyphs is None:
            return None
        try:
            from fontTools.pens.recordingPen import DecomposingRecordingPen
            code = self.fi.encode_char(ch)
            # A letter the document does not use may be there in name only
            if code is None or code not in self.fi.used_codes:
                return None
            name = self._names.get(code) if self._names else ch
            if name is None or name not in self._glyphs:
                return None
            pen = DecomposingRecordingPen(self._glyphs)
            self._glyphs[name].draw(pen)
            ends = [args[-1] for op, args in pen.value if args and args[-1] is not None]
            if not ends:
                return None
            xs = [x for x, _y in ends]
            flat = 12.0 / self._unit
            foot, start, here = 0.0, None, None
            for op, args in pen.value:
                there = start if op == "closePath" else args[-1] if args else None
                if op == "moveTo":
                    start = there
                elif here and there and abs(here[1]) < flat and abs(there[1]) < flat:
                    foot += abs(there[0] - here[0])
                here = there
            return tuple(v * self._unit for v in (
                max(xs) - min(xs), max(y for _x, y in ends), foot))
        except Exception:
            return None

    def serif(self) -> Optional[bool]:
        """Do these letters have serifs? None if there is nothing to judge from."""
        own = self._own_serif()
        if own is not None:
            return own
        # The other styles of the family, used elsewhere in the document
        family = _STYLE.sub("", self.fi.display_name).lower()
        for other in list((self.fi.siblings or {}).values()):
            if other is not self.fi and family and \
                    _STYLE.sub("", other.display_name).lower() == family:
                verdict = program_of(other)._own_serif()
                if verdict is not None:
                    return verdict
        return None

    def _own_serif(self) -> Optional[bool]:
        if self.fi.flags & 64 or re.search(r"ital|obli", self.fi.display_name, re.I):
            return None               # italics have hardly any serif to show
        votes = [s[0] / s[1] > least for ch, least in _STEMS.items()
                 for s in [self.shape(ch)] if s and s[1] > 0]
        votes += [s[2] / s[0] > _FEET_SHARE for ch in _FEET
                  for s in [self.shape(ch)] if s and s[0] > 0]
        return sum(votes) * 2 > len(votes) if votes else None

    def height(self, chars: str) -> float:
        """Height of the first of these letters the document uses, 0 if none."""
        return next((s[1] for ch in chars for s in [self.shape(ch)] if s), 0.0)


def program_of(fi) -> Program:
    if fi.program is None:
        fi.program = Program(fi)
    return fi.program
