"""Hebrew: reading the page in the right order, and writing back to it."""
from pathlib import Path

import fitz
import pytest

from engine.bidi import to_logical, to_visual
from engine.document import analyze, process
from engine.search import Finder

FONT = Path('/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf')
needs_font = pytest.mark.skipif(not FONT.exists(), reason='Liberation Sans is not installed')


def hebrew_pdf():
    """
    A right-aligned invoice line the way generators store it: letters backwards,
    digits in a font of their own, every run positioned separately, and an
    amount in a column further left.
    """
    font = fitz.Font(fontfile=str(FONT))
    doc = fitz.open()
    page = doc.new_page()
    letters = [('סדנאות על רכישת כלים'[::-1], 'heb'), (' ,', 'num'),
               ('בתאריך '[::-1], 'heb'), ('23/12/2026', 'num')]
    x = 545
    for text, name in letters:
        x -= font.text_length(text, 11)
        page.insert_text((x, 100), text, fontsize=11, fontname=name, fontfile=str(FONT))
    page.insert_text((60, 100), '4,000.00', fontsize=11, fontname='num', fontfile=str(FONT))
    page.insert_text((60, 140), '12 34 56 78 90', fontsize=11, fontname='num', fontfile=str(FONT))
    return doc.tobytes(garbage=3)


def words(raw):
    with fitz.open(stream=raw, filetype='pdf') as doc:
        return {w[4]: w[:4] for w in doc[0].get_text('words')}


def reads(raw):
    """The lines of the page as a person reads them."""
    return [o.raw for o in analyze(raw, [Finder(id='l', kind='regex', query='.+')]).occurrences]


@pytest.mark.parametrize('text', [
    'תאריך: 23/12/2026', 'סה״כ התקבל: 4,000.00 ₪', 'חשבונית (מקור) מספר 1001 מיום 23/12/2026',
    'הופק ב-23/12/2026, 11:34', 'ACME חינוך פיננסי', 'הנחה 25% של ACME Ltd. ועוד'])
def test_order_round_trip(text):
    drawn, _order = to_visual(text, True)
    assert drawn != text
    assert to_logical(drawn, True)[::2] == (text, True)


@needs_font
def test_hebrew_line_grows_to_the_left_with_digits_from_their_own_font():
    raw = hebrew_pdf()
    assert reads(raw)[0] == 'סדנאות על רכישת כלים, בתאריך 23/12/2026'
    # The mark in front of the query is what a messaging app adds on copy.
    result = process(raw, [Finder(id='a', query='\u200fסדנאות', replace='4 סדנאות')])
    assert (result.applied, result.refused) == (1, 0)
    assert result.verification['severity'] == 'exact' and not result.notdef
    assert not result.repairs
    assert reads(result.pdf_bytes)[0] == '4 סדנאות על רכישת כלים, בתאריך 23/12/2026'

    before, after = words(raw), words(result.pdf_bytes)
    right = lambda ws: max(b[2] for b in ws.values() if b[1] < 100 < b[3] + 5)
    assert abs(right(before) - right(after)) < 0.1             # hangs from the right
    assert after['23/12/2026'][0] < before['23/12/2026'][0] - 5   # the rest moved left
    assert after['4,000.00'] == before['4,000.00']             # the other column did not


@needs_font
def test_several_edits_on_one_hebrew_line():
    result = process(hebrew_pdf(), [
        Finder(id='a', query='סדנאות', replace='הרצאות וסדנאות'), Finder(id='d', kind='dates'),
        Finder(id='b', query='כלים', replace='ציוד')], {'type': 'set', 'iso': '2027-01-05'})
    assert (result.applied, result.refused) == (3, 0)
    assert result.verification['severity'] == 'exact' and not result.notdef
    assert reads(result.pdf_bytes)[0] == 'הרצאות וסדנאות על רכישת ציוד, בתאריך 05/01/2027'


@needs_font
def test_hebrew_month_keeps_its_prefix():
    font = fitz.Font(fontfile=str(FONT))
    with fitz.open() as doc:
        text = to_visual('נחתם ביום 23 בדצמבר 2026', True)[0]
        doc.new_page().insert_text((545 - font.text_length(text, 11), 100), text, fontsize=11,
                                   fontname='heb', fontfile=str(FONT))
        raw = doc.tobytes()
    result = process(raw, [Finder(id='d', kind='dates')], {'type': 'shift', 'months': 2})
    assert result.applied == 1 and result.verification['acceptable']
    assert reads(result.pdf_bytes) == ['נחתם ביום 23 בפברואר 2027']


def test_letters_written_in_reading_order_by_stepping_back():
    # MuPDF draws the first letter, then moves the cursor back for each next one.
    with fitz.open() as doc:
        doc.new_page().insert_htmlbox(fitz.Rect(40, 40, 400, 100), '<p dir="rtl">שלום עולם 2026</p>')
        raw = doc.tobytes()
    result = process(raw, [Finder(id='a', query='שלום עולם', replace='עולם שלום')])
    assert result.applied == 1 and result.verification['severity'] == 'exact'
    assert reads(result.pdf_bytes) == ['עולם שלום 2026']


def test_arabic_is_refused_rather_than_drawn_with_the_wrong_shapes():
    with fitz.open() as doc:
        doc.new_page().insert_text((72, 72), 'Old name')
        result = process(doc.tobytes(), [Finder(id='a', query='Old', replace='سلام')])
    assert result.applied == 0 and 'Arabic' in result.results[0]['reason']


def test_glyph_emptied_by_the_subsetter_is_not_mistaken_for_a_drawn_one():
    # A CFF subset keeps the number of the glyphs it drops, with no outline:
    # "7" would come out invisible.
    with fitz.open() as doc:
        doc.new_page().insert_htmlbox(fitz.Rect(40, 40, 400, 100), '<p>Total 1001</p>')
        doc.subset_fonts()
        raw = doc.tobytes()
    result = process(raw, [Finder(id='a', query='1001', replace='1007')])
    assert result.applied == 0 and result.results[0]['missing'] == ['7']
