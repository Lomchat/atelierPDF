"""Regression coverage for positioned glyphs, multiline edits and page margins."""
import os
import json
from pathlib import Path
import fitz
import pytest
from engine.document import process
from engine.search import Finder


def make_pdf(lines, width=595):
    doc=fitz.open();page=doc.new_page(width=width,height=842)
    for x,y,text,positioned in lines:
        if positioned:
            for char in text:
                page.insert_text((x,y),char,fontsize=11)
                x+=fitz.get_text_length(char,fontsize=11)
        else:page.insert_text((x,y),text,fontsize=11)
    result=doc.tobytes();doc.close();return result


def text_of(raw):
    with fitz.open(stream=raw,filetype='pdf') as doc:
        return '\n'.join(page.get_text() for page in doc)


def test_positioned_glyphs_join_but_not_columns_or_lines():
    raw=make_pdf([(72,72,'Old Client',True),(300,72,'Other column',True),(72,100,'Keep this',True)])
    result=process(raw,[Finder(id='name',query='Old Client',replace='New Company')])
    assert result.applied==1 and result.refused==0
    assert result.verification['acceptable']
    text=text_of(result.pdf_bytes)
    assert 'New Company' in text and 'Old Client' not in text
    assert 'Other column' in text and 'Keep this' in text
    result=process(raw,[Finder(id='no',query='Client Other',replace='Wrong')])
    assert result.applied==0


@pytest.mark.parametrize('target',['New Street\nNew City','New Street\nNew City\nNew Country'])
def test_multiline_uses_existing_baselines(target):
    raw=make_pdf([(72,72,'Old Street',False),(72,87,'Old City',False),(72,130,'Do not change 123.45',False)])
    result=process(raw,[Finder(id='addr',kind='regex',query=r'Old Street\s+Old City',replace=target)])
    assert result.applied==1 and result.refused==0
    assert result.verification['acceptable']
    text=text_of(result.pdf_bytes)
    assert 'New Street' in text and 'New City' in text
    assert ('New Country' in text)==('New Country' in target)
    assert 'Old Street' not in text and 'Old City' not in text
    assert 'Do not change 123.45' in text


def test_right_edge_keeps_full_size_and_stays_inside_page():
    raw=make_pdf([(558,72,'OLD',False)])
    result=process(raw,[Finder(id='right',query='OLD',replace='New Company')])
    assert result.applied==1 and result.refused==0
    assert result.verification['acceptable']
    with fitz.open(stream=result.pdf_bytes,filetype='pdf') as doc:
        spans=[s for b in doc[0].get_text('dict')['blocks'] if 'lines' in b for l in b['lines'] for s in l['spans']]
        span=next(s for s in spans if 'New Company' in s['text'])
        assert span['bbox'][2]<=doc[0].rect.width
        assert abs(span['size']-11)<0.01
        assert span['bbox'][2]-span['bbox'][0]>60


def test_private_invoice_regressions():
    directory=os.environ.get('PDF_REGRESSION_FIXTURES')
    if not directory:pytest.skip('Private fixtures are supplied outside the repository')
    root=Path(directory)
    finders=[Finder(id=str(i),**r) for i,r in enumerate(json.loads((root/'rules.json').read_text()))]
    counts={'Anthropic':2,'Cursor':2,'Fal':2,'MassedCompute':0,'Onoff':0,'OpenAI':2,'Seeweb':2,'Shadeform_Direct':1,'Shadeform_Google':1,'Termius':0,'Vercel':1,'Worldstream':2}
    for name,count in counts.items():
        source=next((root/name).glob('*.pdf')).read_bytes()
        result=process(source,finders)
        assert result.applied==count,(name,result.to_dict())
        assert result.refused==0,(name,result.to_dict())
        assert not result.notdef,name
        if count:
            assert result.verification['acceptable'],name
            assert 'Chalco LABS' in text_of(result.pdf_bytes),name
        else:
            assert text_of(source)==text_of(result.pdf_bytes),name
        with fitz.open(stream=result.pdf_bytes,filetype='pdf') as doc:
            for page in doc:
                for trace in page.get_texttrace():
                    for char in trace['chars']:
                        if char[0]>32:
                            assert char[3][2]<=page.rect.width+0.5,(name,char)


def test_explicit_push_overflow_is_rejected_by_verification():
    raw=make_pdf([(558,72,'OLD',False)])
    result=process(raw,[Finder(id='right',query='OLD',replace='A very long company name')],
                   fits={'p0-1':'push'},anchors={'p0-1':'left'})
    assert result.verification['acceptable'] is False
    assert result.verification['outside_page_glyphs'] > 0


def pieces(*parts, size=12):
    """One line where every piece has a position of its own: (text, size, rise)."""
    doc = fitz.open(); page = doc.new_page(); x = 72
    for part in parts:
        text, fs, rise = part if isinstance(part, tuple) else (part, size, 0)
        page.insert_text((x, 100 - rise), text, fontsize=fs)
        x += fitz.get_text_length(text, fontsize=fs)
    return doc.tobytes()


def drawn(raw):
    """Glyphs from left to right, and those drawn over their neighbour."""
    with fitz.open(stream=raw, filetype='pdf') as doc:
        glyphs = sorted((c[2][0], c[3], chr(c[0])) for s in doc[0].get_texttrace() for c in s['chars'])
    text = ''.join(g[2] for g in glyphs)
    return text, [a[2] + b[2] for a, b in zip(glyphs, glyphs[1:]) if a[1][2] > b[1][0] + 1]


@pytest.mark.parametrize('rules, expected', [
    ([('Jean Dupont', 'Christophe Alexandre Martin')],
     'Contrat avec Christophe Alexandre Martin habitant Paris'),
    ([('Jean Dupont', 'Al Li')], 'Contrat avec Al Li habitant Paris'),
    # Both edits of a line must survive, whichever way each could be written.
    ([('Jean Dupont', 'Christophe Alexandre Martin'), ('Paris', 'Marseille')],
     'Contrat avec Christophe Alexandre Martin habitant Marseille'),
])
def test_longer_text_pushes_pieces_positioned_on_their_own(rules, expected):
    raw = pieces('Contrat avec ', 'Jean Dupont', ' habitant Paris')
    result = process(raw, [Finder(id=str(i), query=q, replace=r) for i, (q, r) in enumerate(rules)])
    assert (result.applied, result.refused) == (len(rules), 0)
    assert result.verification['severity'] == 'exact'
    assert drawn(result.pdf_bytes) == (expected, [])


def test_exponent_follows_the_text_it_goes_with():
    raw = pieces('the area x', ('2', 7, 5), ' and the rest')
    result = process(raw, [Finder(id='a', query='area', replace='total surface')])
    assert result.applied == 1 and result.verification['severity'] == 'exact'
    assert drawn(result.pdf_bytes) == ('the total surface x2 and the rest', [])


def test_text_is_condensed_rather_than_drawn_over_the_next_column():
    raw = make_pdf([(72, 100, 'Total due', False), (135, 100, '4,000.00', False)])
    result = process(raw, [Finder(id='a', query='Total', replace='Grand total amount')])
    assert result.applied == 1 and drawn(result.pdf_bytes)[1] == []
    assert '4,000.00' in text_of(result.pdf_bytes)


def test_text_drawn_over_its_neighbour_fails_the_verification():
    raw = make_pdf([(72, 100, 'Total', False), (102, 100, '4,000.00', False)])
    rules = [Finder(id='a', query='Total', replace='Grand total')]
    result = process(raw, rules, fits={'p0-1': 'exact'})        # forced: it runs over
    assert result.verification['acceptable'] is False
    assert result.verification['severity'] == 'drift'
    assert [(o['page'], o['new']) for o in result.overlaps] == [(0, 'Grand total')]
    assert not process(raw, rules).overlaps


@pytest.mark.parametrize('under', [
    [(72.4, 100, 'Client Martin SA', False)],                   # simulated bold
    [(72, 101, '_' * 60, False)],                               # form line
    [(72, 100, 'Some older text, corrected on top', False)],
])
def test_text_layered_on_purpose_is_not_reported(under):
    raw = make_pdf(under + [(72, 100, 'Client Martin SA', False)])
    result = process(raw, [Finder(id='a', query='Martin', replace='Christophe')])
    assert result.applied and not result.overlaps
    assert result.verification['acceptable']


def test_text_after_an_exponent_moves_too():
    raw = pieces('see the former', ('1', 7, 5), '. Next', ' sentence')
    result = process(raw, [Finder(id='a', query='former', replace='previous one')])
    assert result.applied == 1 and not result.overlaps
    assert drawn(result.pdf_bytes) == ('see the previous one1. Next sentence', [])


def test_longer_text_stops_before_a_column_that_is_not_level():
    # The other column falls between two lines: no word is at the same height.
    raw = make_pdf([(72, 100, 'the first column is at least the', False),
                    (250, 94, 'Other column', False), (250, 107, 'goes on here', False)])
    result = process(raw, [Finder(id='a', query='the', replace='all of these', whole_word=True)])
    assert result.applied == 2 and not result.overlaps
    assert result.verification['acceptable']


def test_accent_drawn_on_its_own_does_not_cut_the_line():
    # TeX writes "Gál" as G, then the accent, then "al" starting under it.
    width = lambda t: fitz.get_text_length(t, fontsize=12)
    x = 72 + width('by A. G')
    raw = make_pdf([])
    with fitz.open(stream=raw, filetype='pdf') as doc:
        for at, text in ((72, 'by A. G'), (x + 1.3, '\u00b4'), (x, 'al and others')):
            doc[0].insert_text((at, 100), text, fontsize=12)
        raw = doc.tobytes()
    result = process(raw, [Finder(id='a', query='by', replace='written by')])
    assert result.applied == 1 and not result.overlaps
    shift = width('written by') - width('by')
    with fitz.open(stream=result.pdf_bytes, filetype='pdf') as doc:
        start = {chr(c[0]): c[2][0] for s in doc[0].get_texttrace() for c in s['chars']}
    assert start['G'] == pytest.approx(x - width('G') + shift, abs=0.1)
    assert start['\u00b4'] == pytest.approx(x + 1.3 + shift, abs=0.1)
