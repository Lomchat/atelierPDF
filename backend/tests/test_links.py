"""Links: what a replaced address opens must change with what it says."""
import fitz
import pytest

from engine.document import process
from engine.links import addresses, rewrite
from engine.search import Finder


@pytest.mark.parametrize('uri, old, new, expected', [
    ('https://www.old.com/contact?x=a%20b', 'www.old.com', 'new.org', 'https://new.org/contact?x=a%20b'),
    ('https://shop.old.com/a', 'old.com', 'new.org', 'https://shop.new.org/a'),
    ('https://old.community/', 'old.com', 'new.org', None),
    ('https://old.com/very/long-path', 'old.com/very/lo', 'new.org/very/lo', 'https://new.org/very/long-path'),
    ('https://tracker.example/r?u=old.com', 'old.com', 'new.org', None),
    ('mailto:Me@old.com?subject=Hi', 'me@old.com', 'you@new.org', 'mailto:you@new.org?subject=Hi'),
    ('mailto:info@old.com', 'old.com', 'new.org', 'mailto:info@new.org'),
    ('tel:+972585551234', '058-555-1234', '03-123-4567', 'tel:+97231234567'),
    ('mailto:me@old.com', 'me@old.com', 'www.new.org', 'https://www.new.org'),
])
def test_target_follows_the_address(uri, old, new, expected):
    assert rewrite(uri, addresses(old)[0][2], addresses(new)[0][2]) == expected


def links_of(raw):
    with fitz.open(stream=raw, filetype='pdf') as doc:
        return [link['uri'] for link in doc[0].get_links()]


def test_links_of_a_document():
    lines = [('Mail: jean@old.com, thanks', 'mailto:jean@old.com'),
             ('Write to us', 'mailto:jean@old.com'),          # same mailbox, other words
             ('Our site', 'https://www.old.com/shop'),
             ('Jean Dupont', 'https://people.example/jean'),  # a name is no address
             ('www.old.com', 'https://t.example/AbC')]        # tracker: cannot follow
    with fitz.open() as doc:
        page = doc.new_page()
        for n, (text, uri) in enumerate(lines):
            y = 100 + 30 * n
            page.insert_text((72, y), text, fontsize=11)
            page.insert_link({'kind': fitz.LINK_URI, 'uri': uri, 'from': fitz.Rect(
                72, y - 11, 72 + fitz.get_text_length(text, fontsize=11), y + 3)})
        raw = doc.tobytes()
    result = process(raw, [Finder(id='a', query='old.com', replace='new.org'),
                           Finder(id='b', query='Jean Dupont', replace='Paul Martin'),
                           Finder(id='c', query='jean@', replace='paul@')])
    assert result.refused == 0 and result.verification['acceptable']
    assert links_of(result.pdf_bytes) == [
        'mailto:paul@new.org', 'mailto:paul@new.org', 'https://new.org/shop',
        'https://people.example/jean', 'https://t.example/AbC']
    assert [link['old'] for link in result.links if not link['new']] == ['https://t.example/AbC']


def test_an_address_kept_on_purpose_keeps_its_link():
    with fitz.open() as doc:
        page = doc.new_page()
        for y in (100, 130):
            page.insert_text((72, y), 'me@old.com', fontsize=11)
            page.insert_link({'kind': fitz.LINK_URI, 'uri': 'mailto:me@old.com',
                              'from': fitz.Rect(72, y - 11, 140, y + 3)})
        raw = doc.tobytes()
    rules = [Finder(id='a', query='me@old.com', replace='you@new.org')]
    first = process(raw, rules, selection=['p0-1'])
    assert links_of(first.pdf_bytes) == ['mailto:you@new.org', 'mailto:me@old.com']
