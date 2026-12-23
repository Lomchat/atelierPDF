# Atelier PDF

**Replace text in a PDF without moving anything else — and prove it.**

A PDF does not store text. It stores glyph codes placed at absolute coordinates,
drawn with fonts that are usually embedded as amputated subsets. That is why
"just edit the text" tools produce shifted lines, blank boxes and quietly broken
documents.

Atelier PDF rewrites the glyph codes where they are, in the original font, with
the original metrics — then renders both versions and compares them pixel by
pixel to show you exactly what changed and, more importantly, what did not.

<sub>Python · FastAPI · pikepdf · PyMuPDF · fontTools — no build step, no
JavaScript dependencies.</sub>

---

## What it does

**Find and replace, on batches of documents.** Drop several PDFs, write your
rules once, they apply to all of them. Download the results as one archive.

- **Literal search** with case sensitivity, whole-word, and tolerant matching of
  whitespace and punctuation variants — so `l'article` still finds `l’article`,
  and a query with a space still matches a name broken across two lines.
- **Regular expressions** with capture groups: `INV-(\d{4})-(\d+)` → `NO-$2/$1`.
- **Date detection** as a specialised finder: it recognises `15/03/2024`,
  `2024-03-15`, `March 15, 2024`, `1er mars 2020`, `31 décembre 2025`… works out
  the document's own day/month convention from its unambiguous dates, and
  **rewrites in the source format**. Shift every date by a year, or map date A to
  date B regardless of how each occurrence is written.

**Every replacement is inspected before it is applied.** Per match you see the
strategy, the width effect, the font involved, and whether it is refused and why.
You can override the target text, exclude a match, or force how its width is
handled.

**Nothing is produced silently.** If a font cannot render a character, the
replacement is refused with an explanation rather than emitting a blank box.

---

## How it stays faithful

### Four rewriting strategies

The engine always picks the highest one that applies, and tells you which.

| Strategy | When | Fidelity |
|---|---|---|
| `inplace` | same character count, unchanged advance width | each code is swapped **in its own operator**, not one kerning value is touched |
| `words` | the source separates words with kerning, not space glyphs (TeX) | each word rewritten in place; no space glyph is ever needed |
| `recomposed` | different length or width | rewritten as one block, width made up for (below) |
| `blocked` | glyph missing and unrepairable, font not editable | refused, with the reason |

Why `inplace` matters: in almost every text font the ten digits share one
advance width. Replacing a date digit for digit therefore has a width delta of
**0.000 pt** — the rendering is mathematically unchanged outside the glyphs
themselves.

### Three ways to handle width

Replacing `Jean Dupont` with `Christophe-Alexandre de La Tour` is 114 points
wider. There is no single right answer, so the engine measures the page and
decides — and lets you override per match.

| Mode | Effect |
|---|---|
| `exact` | kerning compensation; the rest of the line does not move by a point |
| `fit` | horizontal scaling (`Tz`) to occupy exactly the original width |
| `push` | natural width; the line grows and pushes what follows |

`auto` chooses from the real geometry: the distance to the **next glyph** on the
line, and the distance to the right edge of the text area. Negligible delta →
`exact`. Imperceptible stretch (±3 %) → `fit`. A wide gap after the text, so a
table cell or a column → preserve the zone. Running text → `push`, which is what
a word processor would do.

A PDF line is often made of pieces that each have their own position: one per
font, per word, sometimes per letter. Nothing links them, so the engine moves
every piece that follows, exponents and symbols included.

When a line is full, crushing the new word alone would show. The whole line takes
its share instead, as a typesetter would do: the spaces tighten first, then every
letter by a few percent, and only then the new text a little more. A line stops at
the edge of its own column. An amount or a column title aligned on its right edge
stays aligned there and grows to the left, a centred title stays centred, and
underlines and clickable areas follow the words they belong to.

### Links

A link has the address one reads and the address it opens. Replacing a web or
e-mail address or a phone number changes both, in every link that leads there,
"Write to us" buttons and bookmarks included. The path and the parameters are kept.
A link laid on ordinary words keeps its target, and one that goes through a tracker
cannot follow: the report lists what changed and what still opens the old address.

### Hebrew and mixed-direction lines

A PDF stores what is drawn, from left to right, so a Hebrew word sits in the file
with its last letter first. The engine rebuilds each line from the position of
its glyphs and puts it back in reading order (Unicode bidirectional algorithm):
you search and replace the text as you read it, `סה"כ` finds `סה״כ`, and
`23 בדצמבר 2026` is a date like any other.

Writing follows the same logic. The line hangs from its right edge, so a longer
word pushes what follows to the **left**. Characters the Hebrew font lacks,
digits first of all, are borrowed from the font that already draws them on that
line.

### Font repair

An embedded subset only contains the glyphs the document happened to use. Ask for
an `8` in a font that never needed one and you get a blank box.

Atelier PDF finds the original font on the system, extracts the missing glyphs,
scales them to the subset's units per em, and **grafts them into the embedded
font** — updating the glyph program, the width array, the CID-to-GID map and the
`ToUnicode` table. If the font is not on the server you can upload it. The result
is still the same font, just less amputated.

Source fonts are looked up among the system fonts, then in `data/fonts/`: drop a
`.ttf` there to make it available to every document (Noto Sans Hebrew and Inter,
the font of Stripe invoices, are good candidates: few servers have them). When only a neighbour is found, it is at least
one of the same weight and the same kind: whether the letters have serifs, and how
tall they are, is read from the outlines the document contains, not from its name.

Only TrueType programs can be completed that way. For the others (PostScript, in all
its formats, and fonts that are not embedded) the missing letters go to a small font of
their own, added to the document and used just for them, in the middle of a word if
need be. Drawn from the same source font, they cannot be told apart.

### Proof, not promise

After surgery both versions are rendered at 110 dpi, the regions that are
*supposed* to change are masked, and whatever differs outside is measured.

The mask is **computed** — the original box extended by the width delta, plus the
rest of the line when a replacement deliberately pushes it — never found by
searching for a string. Three verdicts rather than a boolean, because rendering
is not perfectly deterministic:

- `exact` — not one pixel changed outside the replaced regions;
- `negligible` — a handful of isolated antialiasing pixels, rasterisation noise;
- `drift` — content actually moved; the report says so and the Verify tab shows
  where, in red.

Pixel comparison has one structural blind spot: a **blank box appears exactly
where a change is expected**, so it can never be seen by comparing images. A
second, independent check reads the glyph id actually used for every character —
id 0 is `.notdef` by definition, and a positive id with a zero-width box means
the glyph does not exist. A single one forces the verdict to fail.

The same goes for **text drawn over other text**: it happens on the rest of the
line, which is masked too. A third check compares glyph boxes before and after,
and reports the overlaps that were not there. What the source layers on purpose
(simulated bold, form lines, watermarks, text hidden under its correction) is left
alone. An overlap fails the verdict and is framed in red in the Verify tab; the
public API then returns an error instead of the file, as for any failed check.

---

## Reference results

Run over the PDFs available on the development machine — technical manuals,
TeX output, invoices, a game manual — with both text and date replacements:

| Document | Pages | Replacement | Applied | Verdict |
|---|---|---|---|---|
| valgrind_manual.pdf | 339 | `Memcheck` → `MemTest` | 347 | exact, 0 px |
| hwloc-a4.pdf | 273 | `hwloc` → `topolib` | 4000 | negligible, 78 px |
| SystemTap_Guide.pdf | 96 | `SystemTap` → `TraceKit` | 492 | exact, 0 px |
| nettle.pdf (TeX) | 121 | `Nettle` → `Ortie` | 171 | exact, 0 px |
| bzip2 manual (TeX) | 38 | `bzip2` → `compressor-x` | 139 | exact, 0 px |
| WoW Manual.pdf | 114 | `Azeroth` → `Terra` | 27 | exact, 0 px |

Also covered: all four page rotations, invisible OCR layers, shared form
XObjects, offset CropBoxes, encrypted documents, digitally signed documents.
No blank boxes anywhere.

---

## Running it

Requires Python 3.9+ and the system fonts you want available for repair.

```bash
git clone https://github.com/Lomchat/atelierPDF.git
cd atelierPDF
python3 -m venv venv
./venv/bin/pip install -r backend/requirements.txt
cp .env.example .env
# Set ADMIN_USERNAME and ADMIN_PASSWORD in .env before starting.
chmod 600 .env
cd backend && ../venv/bin/uvicorn main:app --port 10560
```

Open `http://localhost:10560`. The app serves both the API and the static
frontend from a single port — there is no build step and no bundler.

Uploaded documents, renders and session state live in `data/`, which is
git-ignored and purged after three hours.

### Deployment

`deploy/` contains the systemd unit and the Caddy block used in production, and an
Apache virtual host for those who prefer it.
Adjust the paths and the host name.

```bash
sudo cp deploy/pdf.service /etc/systemd/system/
sudo systemctl enable --now pdf
```

The unit passes `--timeout-worker-healthcheck 120` to uvicorn. With the default
(5 s), a worker that saves a large PDF is killed in the middle of its request:
pikepdf holds the GIL during the save, so the worker cannot answer the health
check.

---

## Public API and administration

Interactive Swagger documentation: **https://pdf.chalco.website/api/docs**,
also linked from the home page. No API key is required.

`POST /api/replace` takes one or more `files` and a JSON array of `equivalences`
in a multipart form. All equivalences apply to each original document; rules
are not chained. Text, regex and date rules use the same engine as the platform.

```bash
curl --fail-with-body https://pdf.chalco.website/api/replace \
  -F 'files=@invoice.pdf;type=application/pdf' \
  -F 'equivalences=[{"query":"2024","replace":"2025"},{"query":"Jean Dupont","replace":"Marc Dubois"}]' \
  -o invoice-modified.pdf
```

Repeat `-F 'files=@another.pdf;type=application/pdf'` for multiple files and save
the response as `.zip`. The archive includes all resulting PDFs and `report.json`.
A single input returns a PDF. Files with no matches are returned unchanged.
`X-Replacements-Applied` reports the replacement count; `X-Operation-Id` links
the response to the admin log. Outputs use an `_1` suffix and duplicate names
are disambiguated.

Optional form fields: `locale=fr|en`, `auto_repair=true`, `verify=true`, and
`date_rule` as JSON. For example, use `equivalences=[{"kind":"dates"}]` with
`date_rule={"type":"shift","years":1}` or
`date_rule={"type":"map","pairs":{"2024-03-15":"2025-03-15"}}`.

Limits: 24 files, 40 MiB per file, 160 MiB total, 800 pages per document,
24 equivalences, 4000 matches per document and 240 seconds of processing.
This endpoint takes one request body: behind a proxy that caps bodies (Cloudflare
Free: 100 MB) the whole request must also fit under that cap. Larger batches go
through the interactive platform, which uploads in chunks.
Invalid files, refused replacements or failed visual verification return a JSON
error for the whole request (400/413/422/504), with no partial download.
The API uses a temporary process and directory, both released before returning
the result; it creates no persistent PDF session.

**Administration:** https://pdf.chalco.website/admin uses a normal login form
over HTTPS and a secure HttpOnly session cookie, valid for eight hours. The
logout button revokes the session on the server. Sessions are shared by both
workers and survive restarts; changing the credentials invalidates them. Configure `ADMIN_USERNAME` and `ADMIN_PASSWORD` in the root `.env`
(ignored by Git, mode 600); restart the service after changing them. An example
without production credentials is provided in `.env.example`.

The paginated, searchable log records platform and API operations: timestamp,
client IP, origin, path, HTTP status, duration, filenames, sizes, submitted rules,
replacement results and errors. It stores metadata only, never PDF binaries,
page images or whole-document extracted text. Source labels are informational
and inferred from the client, not an authentication mechanism. Existing
`data/usage.log` entries are imported once as historical records.

The SQLite database `data/operations.sqlite3` persists across service restarts
and supports the two server workers. Both the admin page and its data endpoint
require authentication and send `Cache-Control: no-store`. The platform's
interactive PDFs and renders retain their existing three-hour expiration.

Run the integration tests with a separate test dependency install:

```bash
.venv/bin/pip install -r backend/requirements-dev.txt
.venv/bin/pytest backend/tests -q
```

## Session API

The unit of work is a **batch**: N documents sharing the same rules.

```
POST   /api/uploads                                  {filename, size, chunk_size, lot?} → upload id
PUT    /api/uploads/{up}/chunks/{i}?offset=          raw bytes of chunk i
GET    /api/uploads/{up}                             chunks received so far
DELETE /api/uploads/{up}                             abandon
POST   /api/lots/from-uploads                        {uploads: [up], locale} → batch + analyses
POST   /api/lots/{id}/documents/from-uploads         add finished uploads to a batch
GET    /api/limits                                   size limits, chunk size, free space

POST   /api/lots                                     multipart files[] → batch (small files)
POST   /api/lots/{id}/documents                      multipart, add more
DELETE /api/lots/{id}/documents/{doc}

POST   /api/lots/{id}/scan                           rules → matches per document
POST   /api/lots/{id}/simulate                       full result, writes nothing
POST   /api/lots/{id}/apply                          applies and verifies

GET    /api/lots/{id}/documents/{doc}/page/{n}.png   ?v=before|after&r=&dpi=
GET    /api/lots/{id}/documents/{doc}/diff/{n}.png   ?r=&dpi=, verification image
GET    /api/lots/{id}/documents/{doc}/download
GET    /api/lots/{id}/download                       ZIP of modified documents, "_1" suffix

POST   /api/lots/{id}/fonts                          upload a source font for repair
```

Each document carries a `rev`, bumped by every apply and returned by it. Put it
in `r=` on the "after" and diff images: renders are cached for ten minutes, so
without it a second apply would show the first one's images.

A rule looks like this:

```json
{
  "finders": [
    {"id": "f1", "kind": "text",  "query": "Jean Dupont", "replace": "Marc Dubois",
     "case_sensitive": false, "whole_word": false, "loose": true},
    {"id": "f2", "kind": "regex", "query": "INV-(\\d{4})-(\\d+)", "replace": "NO-$2/$1"},
    {"id": "f3", "kind": "dates"}
  ],
  "date_rule": {"type": "shift", "years": 1},
  "per_doc": {"d0": {"overrides": {}, "fits": {}, "exclude": []}}
}
```

### Chunked uploads

The browser sends every file in chunks of 32 MiB (Cloudflare Free refuses
request bodies over 100 MB), three at a time, and retries a failed chunk up to
five times with growing waits (1, 2, 4, 8, 16 s): a lost chunk never restarts
the file. The server reserves the file's full size on disk when the upload
starts, writes each chunk at its offset as it arrives, accepts the same chunk
twice, refuses a wrong offset or length, and moves the finished file into the
batch without copying it. Uploads left idle for an hour are deleted.

Batch limits: 1 GiB per file, 4 GiB per batch, 24 documents. The engine holds a
whole document in memory (about 4.5 times its size at peak), which sets the
per-file limit. An upload is refused (507) when the disk would keep less than
twice the file's size plus 1 GiB free.

```bash
# upload a PDF with curl, one 32 MiB chunk at a time
CH=$((32*1024*1024)); SIZE=$(stat -c %s big.pdf)
UP=$(curl -s -H 'Content-Type: application/json' \
  -d "{\"filename\":\"big.pdf\",\"size\":$SIZE,\"chunk_size\":$CH}" \
  https://pdf.chalco.website/api/uploads | jq -r .id)
for i in $(seq 0 $(( (SIZE-1)/CH ))); do
  dd if=big.pdf bs=$CH skip=$i count=1 status=none | curl -s --retry 5 -X PUT \
    --data-binary @- "https://pdf.chalco.website/api/uploads/$UP/chunks/$i?offset=$((i*CH))"
done
curl -s -H 'Content-Type: application/json' -d "{\"uploads\":[\"$UP\"]}" \
  https://pdf.chalco.website/api/lots/from-uploads
```

Removal is a **denylist**, never an allowlist: `exclude` holds stable identities
(page + content unit + offset + text). An allowlist computed by the client goes
stale the moment a rule changes, and would silently drop work.

---

## Known limits

Stated plainly, because the tool refuses rather than guesses:

- **Scanned pages with no text layer** — nothing is editable without OCR.
- **Invisible OCR layers** — editable, but the visible image does not change.
  Flagged.
- **Dense formulas** — on a line that is pushed, a large operator or a stacked
  index may stay behind. The overlap check reports it if it ends up under text.
- **Arabic script** — text can be searched, and numbers replaced, but writing
  Arabic letters is refused: their shape depends on their neighbours.
- **Digital signatures** — any modification invalidates them, by design.
- **Encryption** — the document is rewritten in the clear; print and copy
  restrictions are lost.

---

## A word on what this is for

Replacing text in a PDF is how you correct an archive, prepare a template, or
anonymise a test corpus. It is also how you forge a document. The hosted instance
timestamps usage. You are responsible for what you produce.

---

## Licence

MIT. See [LICENSE](LICENSE).


## Engine fixes — 2026-09-08

Positioned glyphs now join only when adjacent on the same baseline, with traceable
character offsets preserved. Separate lines and columns remain distinct. This
supports producers that emit a separate text matrix for every letter.

Multiline replacement values are written on existing source baselines, rather
than encoding newlines as glyphs. If a replacement has more lines than available
source groups, trailing lines share the final baseline, separated by a comma.
This preserves all supplied address text without inserting a new line into a
neighbouring field. General paragraph reflow is not supported.

Simple TrueType repair initializes the format-2 post table when converting from
format 3 and updates symbolic (3,0) cmap entries at the font's existing code offset.
The injected glyph must be reachable by the renderer, not merely by ToUnicode.

Automatic fitting accounts for following text in other content runs. Isolated
right-aligned labels near the page edge expand to the left at their natural size;
the verification mask includes that expected shift. Other overflowing automatic
fits condense within their region instead of accepting off-page text. Verification
also compares visible glyph traces against page bounds, independently of pixel
masks, and rejects newly clipped glyphs (including explicitly forced overflow).

Validation: 21 tests, including the existing API suite, synthetic positioned-glyph,
multiline, margin and forced-overflow regressions, and optional private fixtures.
Private invoice fixtures are kept outside Git under data/repair-20260908; enable
with PDF_REGRESSION_FIXTURES. Never add these PDFs to the public repository.
