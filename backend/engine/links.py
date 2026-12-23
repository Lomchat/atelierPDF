"""
Links: when the text that changes is an address, what it opens changes too.

A link has two addresses, the one that is read and the one that is opened.
Replacing only the first leaves a document that says "new.com" and opens
"old.com", without anything to show for it.

Only addresses are concerned: web, e-mail, telephone. A link laid on a name or
on "Pay online" keeps its target, since nothing in the text says where it should
now lead. On the other hand every link to a replaced address follows, whatever
its text: "Write to us" opens the same mailbox as the address printed above it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote, unquote

import pikepdf

EMAIL, WEB, PHONE = "email", "web", "phone"

_ADDRESS = re.compile(
    r"(?P<email>[\w.+%-]+@[\w-]+(?:\.[\w-]+)+)"
    r"|(?P<web>(?:(?:https?|ftp)://|www\.)[^\s<>\"'«»“”]+"
    r"|(?<![\w@.-])(?:[\w-]+\.)+[^\W\d_]{2,24}(?![\w@-])(?:[:/?#][^\s<>\"'«»“”]*)?)"
    r"|(?P<phone>(?<![\w.,/-])[+(]?\d[\d \u00a0\u202f().-]{6,}\d(?![\w/-]|[.,]\d))",
    re.IGNORECASE)

_SCHEME = re.compile(r"^(https?|ftp)://", re.IGNORECASE)


@dataclass(frozen=True)
class Address:
    kind: str
    text: str

    @property
    def core(self) -> str:
        """What makes two spellings the same address."""
        if self.kind == PHONE:
            return re.sub(r"\D", "", self.text).lstrip("0")
        text = self.text.lower()
        if self.kind == WEB:
            text = re.sub(r"^www\.", "", _SCHEME.sub("", text)).rstrip("/")
        return text


@dataclass
class Swap:
    """An address of the text that became another one, or no address at all."""

    page: int
    box: Optional[Sequence[float]]       # in the frame of the render
    old: Address
    new: Optional[Address]


def addresses(text: str) -> List[Tuple[int, int, Address]]:
    out = []
    for m in _ADDRESS.finditer(text):
        found = m.group().rstrip(".,;:!?)]}")
        out.append((m.start(), m.start() + len(found), Address(m.lastgroup, found)))
    return out


def swaps_of(line: str, hits: Sequence[Tuple[int, int, str]]
             ) -> List[Tuple[int, Address, Optional[Address]]]:
    """
    The addresses of a line that its replacements, [(start, end, new text)],
    change: [(index of a replacement, old, new)].
    """
    hits = sorted(hits)
    out = []
    for start, end, old in addresses(line):
        touching = [n for n, h in enumerate(hits) if h[0] < end and h[1] > start]
        if not touching:
            continue
        # The same stretch once everything is replaced, widened to what the
        # replacements cover beyond the address.
        lo = min(start, hits[touching[0]][0])
        hi = max(end, hits[touching[-1]][1])
        after, pos = "", lo
        for n in touching:
            after += line[pos:hits[n][0]] + hits[n][2]
            pos = hits[n][1]
        after += line[pos:hi]
        found = [a for _s, _e, a in addresses(after)]
        new = next((a for a in found if a.kind == old.kind), found[0] if found else None)
        if new is None or new.core != old.core:
            out.append((touching[0], old, new))
    return out


# --------------------------------------------------------------------------
# One target
# --------------------------------------------------------------------------


def _encode(text: str) -> str:
    """An address as typed, in the ASCII a PDF wants for a target."""
    m = re.match(r"^((?:https?|ftp)://)?([^/?#:]*)(.*)$", text, re.IGNORECASE | re.DOTALL)
    host = m.group(2)
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            host = quote(host)
    return (m.group(1) or "") + host + quote(m.group(3), safe=":/?#[]@!$&'()*+,;=%~-._")


def _fresh(new: Address, scheme: str = "https://") -> str:
    """A target made from scratch, for an address of another kind."""
    if new.kind == EMAIL:
        return "mailto:" + quote(new.text, safe="@.+-_")
    if new.kind == PHONE:
        return "tel:" + re.sub(r"[^\d+]", "", new.text)
    return _encode(new.text if _SCHEME.match(new.text) else scheme + new.text)


def rewrite(uri: str, old: Address, new: Address) -> Optional[str]:
    """The target once `old` has become `new`, None if it did not lead to `old`."""
    low = uri.lower()

    if low.startswith("mailto:"):
        people, sep, rest = uri[7:].partition("?")
        names = people.split(",")
        if old.kind == EMAIL:
            hit = [unquote(n).strip().lower() == old.core for n in names]
            if not any(hit):
                return None
            if new.kind != EMAIL:
                return _fresh(new)
            fresh = _fresh(new)[7:]
        elif old.kind == WEB and new.kind == WEB and re.fullmatch(r"[\w.-]+", old.core):
            # A domain takes its mailboxes along
            hit = [unquote(n).strip().lower().endswith("@" + old.core) for n in names]
            if not any(hit) or not re.fullmatch(r"[\w.-]+", new.core):
                return None
            names = [n.rsplit("@", 1)[0] + "@" + _encode(new.core) if h else n
                     for n, h in zip(names, hit)]
            return uri[:7] + ",".join(names) + sep + rest
        else:
            return None
        return uri[:7] + ",".join(fresh if h else n for n, h in zip(names, hit)) + sep + rest

    m = re.match(r"^(tel:|sms:|callto:|https?://(?:wa\.me|api\.whatsapp\.com)/)([^?;]*)(.*)$",
                 uri, re.IGNORECASE)
    if m:
        digits = re.sub(r"\D", "", m.group(2))
        if old.kind != PHONE or len(old.core) < 7 or not digits.endswith(old.core):
            return None
        if new.kind != PHONE:
            return _fresh(new)
        if new.text.lstrip("(").startswith(("+", "00")):
            number = ("+" if "+" in m.group(2) else "") + new.core
        else:
            # A local number: the country code of the target still holds
            number = ("+" if "+" in m.group(2) else "") + digits[:-len(old.core)] + new.core
        return m.group(1) + number + m.group(3)

    m = re.match(r"^((?:https?|ftp)://)?(.*)$", uri, re.IGNORECASE | re.DOTALL)
    scheme, rest = m.group(1) or "https://", m.group(2)
    if old.kind != WEB:
        return None
    bare = rest[4:] if rest.lower().startswith("www.") else rest
    plain = unquote(bare)
    if plain.lower().startswith(old.core):
        tail = plain[len(old.core):]
        same_path = old.core.partition("/")[2] == new.core.partition("/")[2] != ""
        if tail and tail[0] not in "/?#:" and not same_path:
            # old.com is not old.community. Only an address cut by the end of a
            # line may stop anywhere, if what was replaced comes before the cut.
            return None
        if new.kind != WEB:
            return _fresh(new)
        # The end of the target is kept as it was written, escapes included
        for cut in range(len(bare) + 1):
            if unquote(bare[cut:]) == tail:
                tail = bare[cut:]
                break
        head = _fresh(new, scheme)
        return head.rstrip("/") + tail if tail.startswith("/") else head + tail
    host, slash, path = bare.partition("/")
    if new.kind == WEB and re.fullmatch(r"[\w.-]+", old.core) \
            and host.lower().endswith("." + old.core) and re.fullmatch(r"[\w.-]+", new.core):
        return scheme + host[:-len(old.core)] + _encode(new.core) + slash + path
    return None


# --------------------------------------------------------------------------
# The whole document
# --------------------------------------------------------------------------


@dataclass
class _Link:
    page: Optional[int]                  # None for a bookmark
    action: object                       # dictionary holding the /URI
    uri: str
    box: Optional[Tuple[float, float, float, float]]


def _actions(holder) -> Iterable[object]:
    """The actions of an annotation or of a bookmark that open an address."""
    todo, seen = [holder.get("/A")], 0
    while todo and seen < 20:
        seen += 1
        action = todo.pop()
        if not isinstance(action, pikepdf.Dictionary):
            continue
        if str(action.get("/S")) == "/URI" and action.get("/URI") is not None:
            yield action
        following = action.get("/Next")
        todo += list(following) if isinstance(following, pikepdf.Array) else [following]


def collect(pdf: pikepdf.Pdf, to_render) -> List[_Link]:
    """
    Every link to an address. `to_render(page, rect)` brings a rectangle of the
    file into the frame of the render.
    """
    out: List[_Link] = []
    for pno, page in enumerate(pdf.pages):
        try:
            annots = list(page.obj.get("/Annots") or ())
        except Exception:
            continue
        for annot in annots:
            try:
                box = None
                for action in _actions(annot):
                    box = box or to_render(pno, [float(v) for v in annot.Rect])
                    out.append(_Link(pno, action, str(action.URI), box))
            except Exception:
                continue
    try:
        node = pdf.Root.get("/Outlines")
        todo, n = [node.get("/First")] if node is not None else [], 0
        while todo and n < 5000:
            item = todo.pop()
            if item is None:
                continue
            n += 1
            out += [_Link(None, a, str(a.URI), None) for a in _actions(item)]
            todo += [item.get("/Next"), item.get("/First")]
    except Exception:
        pass
    return out


def _over(text, link) -> bool:
    """Does a link lie on a text? (its area often bites on the next line)"""
    return text is not None and link is not None \
        and min(text[2], link[2]) - max(text[0], link[0]) > 0.5 \
        and link[1] < (text[1] + text[3]) / 2.0 < link[3]


def update(found: Sequence[_Link], swaps: Sequence[Swap], text_under) -> List[dict]:
    """
    Makes the links follow the addresses that were replaced. `text_under(link)`
    reads the original text a link lies on. Returns what was done; an entry with
    no `new` is a link laid on a replaced address that could not follow.
    """
    # An address replaced in two different ways says nothing about other links
    everywhere: Dict[Tuple[str, str], Optional[Swap]] = {}
    for s in swaps:
        key = (s.old.kind, s.old.core)
        known = everywhere.setdefault(key, s)
        if known is not None and (known.new is None or s.new is None
                                  or (known.new.kind, known.new.core)
                                  != (s.new.kind, s.new.core)):
            everywhere[key] = None

    out: List[dict] = []
    for link in found:
        here = [s for s in swaps if s.page == link.page and _over(s.box, link.box)]
        target = next((t for s in here if s.new
                       for t in [rewrite(link.uri, s.old, s.new)] if t), None)
        if target is None and not here:
            for s in everywhere.values():
                target = rewrite(link.uri, s.old, s.new) if s and s.new else None
                if target:
                    # The user may have kept this very occurrence on purpose
                    shown = [a.core for _s, _e, a in addresses(text_under(link))]
                    if s.old.core in shown:
                        target = None
                    break
        if target == link.uri or (target is None and not here):
            continue
        if target:
            link.action[pikepdf.Name("/URI")] = pikepdf.String(target)
        out.append({"page": link.page, "old": link.uri, "new": target})
    return out
