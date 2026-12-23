"""Letters a document lacks: found in the right font, and really drawn."""
import io

import fitz
import pikepdf
import pytest

from engine.document import process
from engine.fontrepair import default_library
from engine.program import program_of
from engine.search import Finder
from engine.textmap import build_units


def postscript_pdf(html='<p>Total <b>amount</b> 1001</p>'):
    """Text in a PostScript (CFF) font holding only the letters it uses."""
    with fitz.open() as doc:
        doc.new_page().insert_htmlbox(fitz.Rect(40, 40, 500, 200), html)
        doc.subset_fonts()
        return doc.tobytes()


def inked(raw, char):
    """Does this character leave ink on the page?"""
    with fitz.open(stream=raw, filetype='pdf') as doc:
        page = doc[0]
        for span in page.get_texttrace():
            for cp, _gid, _origin, box in span['chars']:
                if chr(cp) == char:
                    return min(page.get_pixmap(dpi=150, clip=fitz.Rect(box)).samples) < 100
    return False


def test_postscript_font_gets_its_missing_letters():
    result = process(postscript_pdf(), [Finder(id='a', query='1001', replace='2 367 kg'),
                                        Finder(id='b', query='amount', replace='quantity')])
    assert (result.applied, result.refused) == (2, 0)
    assert result.verification['severity'] == 'exact' and not result.notdef
    assert all(inked(result.pdf_bytes, ch) for ch in '2367kgqiy')
    with fitz.open(stream=result.pdf_bytes, filetype='pdf') as doc:
        assert 'quantity' in doc[0].get_text() and '2 367 kg' in doc[0].get_text()


def test_missing_letters_are_never_silent():
    # A CFF subset keeps the number of the glyphs it drops, with no outline: "7"
    # used to be taken for present, and came out invisible.
    result = process(postscript_pdf(), [Finder(id='a', query='1001', replace='1007')],
                     auto_repair=False)
    assert result.applied == 0 and result.results[0]['missing'] == ['7']


def test_standard_font_can_borrow_another_script():
    with fitz.open() as doc:
        doc.new_page().insert_text((72, 72), 'Client: Jean, Paris')
        raw = doc.tobytes()
    result = process(raw, [Finder(id='a', query='Jean', replace='\u05d3\u05d5\u05d3')])
    assert result.applied == 1 and not result.notdef and inked(result.pdf_bytes, '\u05d3')


def test_serifs_are_read_from_the_outlines():
    with pikepdf.open(io.BytesIO(postscript_pdf(
            '<p>million</p><p style="font-family:sans-serif">million</p>'))) as pdf:
        _units, fonts = build_units(pdf)
        assert sorted(program_of(f).serif() for f in fonts.values()) == [False, True]


@pytest.mark.parametrize('name, flags, expected', [
    ('ABCDEF+AGaramondPro-Italic', 98, 'LiberationSerif-Italic'),
    ('MyriadPro-Bold', 32, 'LiberationSans-Bold'), ('Arial-BoldMT', 32, 'LiberationSans-Bold'),
    ('TimesNewRomanPS-ItalicMT', 34, 'LiberationSerif-Italic')])
def test_substitute_has_the_kind_and_the_weight(name, flags, expected):
    if 'liberationserif' not in default_library().by_key:
        pytest.skip('Liberation fonts are not installed')
    assert default_library().find(name, flags).ps_name == expected
