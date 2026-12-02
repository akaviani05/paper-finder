"""Read the old SQLite/report formats and copy their useful data in one transaction."""
import hashlib
import json
import re
import sqlite3
from html import unescape
from pathlib import Path

from .model import clean, crossref_record, dblp_record, doi, doi_url, http_url, venue_info
from .store import upsert

PAPER_START = re.compile(r'<div class="paper">')
NEW_REPORT = re.compile(r"\bconst\s+PAPER_DATA\s*=\s*")
SAFE_COLOR = re.compile(r"#[a-fA-F0-9]{6}")


def old_reports(path):
    html = path.read_text(encoding="utf-8")
    match = NEW_REPORT.search(html)
    if match:
        data, _ = json.JSONDecoder().raw_decode(html, match.end())
        yield from data
        return
    for block in PAPER_START.split(html)[1:]:
        def field(name):
            match = re.search(rf'<p class="{name}">(.*?)</p>', block, re.S)
            return match[1] if match else ""

        title = re.search(r"<h3>(?:<span[^>]*>.*?</span>)?\s*(.*?)</h3>", block, re.S)
        identifier = re.search(r'data-doi="([^"]+)"', block)
        if not title or not identifier:
            continue
        venue = clean(field("conference"))
        year = re.search(r"\b(\d{4})$", venue)
        date = re.search(r" on (\d{4}-\d\d-\d\dT[\d:.]+)", field("metadata"))
        number = re.search(r"-?\d+", field("citations"))
        yield {
            "doi": unescape(identifier[1]), "title": title[1], "authors": field("authors"),
            "conference": venue, "year": int(year[1]) if year else 0,
            "citations": int(number[0]) if number else None, "foundDate": date[1] if date else None,
        }


def pdf_name(paper, *, encoded_apostrophe=False):
    names = []
    for author in paper["authors"].split(","):
        parts = author.split()
        if parts and parts[-1].startswith("00"):
            parts.pop()
        if parts:
            names.append(parts[-1])
    title = paper["title"].replace("'", "&apos;") if encoded_apostrophe else paper["title"]
    title = "-".join(re.sub(r"[^a-zA-Z0-9\s]", "", title).split())
    return f"{paper['year'] or 0}-{'-'.join(names) or 'unknown'}-{title}.pdf"


def pdf_key(name):
    return re.sub(r"[^a-z0-9]", "", unescape(name).casefold())


def pdf_lookup(pdfs):
    normalized = {}
    for filename, path in pdfs.items():
        key = pdf_key(filename)
        normalized[key] = None if key in normalized else path

    def find(filename):
        return (pdfs.get(filename) or normalized.get(pdf_key(filename))) if filename else None

    return find


def find_record_pdf(paper, find_pdf):
    exact = find_pdf(pdf_name(paper))
    if exact or "'" not in paper["title"]:
        return exact
    return find_pdf(pdf_name(paper, encoded_apostrophe=True))


def legacy_record(item, find_pdf):
    identifier = doi(item.get("doi"))
    title = clean(item.get("title"))
    if not identifier or not title:
        return None
    year = int(item.get("year") or 0) if str(item.get("year") or "0").isdigit() else 0
    # The old HTML exporter joined venues for merged versions with commas.
    conference = re.split(r"(?<=\b\d{4}),\s+", str(item.get("conference") or ""), maxsplit=1)[0]
    venue, key = venue_info(conference, year)
    cited = item.get("citations")
    paper = {
        "doi": identifier, "title": title, "authors": clean(item.get("authors")), "year": year or None,
        "venue": venue, "venue_key": key, "url": doi_url(identifier),
        "legacy_citations": int(cited) if cited is not None and str(cited).isdigit() else None,
        "added": item.get("found_date") or item.get("foundDate"),
    }
    exact_pdf = find_record_pdf(paper, find_pdf)
    paper["legacy_pdf"] = exact_pdf or find_pdf(item.get("pdf"))
    paper["exact_pdf"] = bool(exact_pdf)
    link = http_url(item.get("link"))
    if link and not link.startswith(("https://sci-hub.", "http://sci-hub.")):
        if link.lower().split("?", 1)[0].endswith(".pdf"):
            paper["pdf_url"] = link
    return paper


def import_state(conn, state):
    read = set(filter(None, map(doi, state.get("readPapers", []))))
    liked = set(filter(None, map(doi, state.get("starredPapers", []))))
    notes = {doi(k): v for k, v in state.get("paperNotes", {}).items() if isinstance(v, str)}
    tags = {doi(k): v for k, v in state.get("paperTags", {}).items() if isinstance(v, list)}
    related = [(doi(pair.get("doi_prior")), doi(pair.get("doi_future")))
               for pair in state.get("relatedWorks", []) if isinstance(pair, dict)]
    all_dois = (read | liked | set(notes) | set(tags) | {value for pair in related for value in pair}) - {None}
    snapshot = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
    pending = []
    mapped = {}
    applied = set()
    for value in sorted(all_dois):
        row = conn.execute("SELECT id FROM papers WHERE doi=?", (value,)).fetchone()
        if not row:
            pending.append(value)
            continue
        mapped[value] = row["id"]
        if not conn.execute("INSERT OR IGNORE INTO migrations VALUES (?)",
                            (f"legacy-state:{snapshot}:{value}",)).rowcount:
            continue
        applied.add(value)
        conn.execute("""
            UPDATE papers SET saved=1, status=CASE WHEN ? AND status='unread' THEN 'finished' ELSE status END,
            liked=max(liked,?), notes=CASE WHEN notes='' THEN ? ELSE notes END WHERE id=?
        """, (value in read, value in liked, notes.get(value, ""), row["id"]))
    for tag in state.get("globalTags", []):
        name, color = str(tag.get("name", "")).strip(), str(tag.get("color", ""))
        if name:
            conn.execute("INSERT OR IGNORE INTO tags VALUES (?,?)",
                         (name, color if SAFE_COLOR.fullmatch(color) else None))
    for value, names in tags.items():
        if value in applied:
            for name in (name.strip() for name in names if isinstance(name, str) and name.strip()):
                conn.execute("INSERT OR IGNORE INTO tags(name) VALUES (?)", (name,))
                conn.execute("INSERT OR IGNORE INTO paper_tags VALUES (?,?)", (mapped[value], name))
    for prior, future in related:
        if prior in mapped and future in mapped and prior != future:
            conn.execute("INSERT OR IGNORE INTO relations VALUES (?,?)", (mapped[prior], mapped[future]))
    return len(mapped), pending


def migrate(store, database, reports=(), state_file=None, pdf_dir=None, *, include_cache=True):
    database = Path(database).resolve()
    if not database.is_file():
        raise ValueError(f"Legacy database does not exist: {database}")
    pdfs = {}
    if pdf_dir:
        pdf_dir = Path(pdf_dir).resolve()
        if not pdf_dir.is_dir():
            raise ValueError(f"Legacy PDF directory does not exist: {pdf_dir}")
        pdfs = {file.name: str(file.resolve()) for file in pdf_dir.glob("*.pdf") if file.is_file()}
    find_pdf = pdf_lookup(pdfs)
    state = json.loads(Path(state_file).read_text(encoding="utf-8")) if state_file else {}
    found = {"database": 0, "reports": 0, "cached_hits": 0, "annotations": 0, "unmatched_annotations": []}
    source = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    try:
        with store.connection(write=True) as conn:
            tables = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "found_papers" not in tables:
                raise ValueError("This database does not have the legacy found_papers table.")
            for row in source.execute("SELECT * FROM found_papers"):
                paper = legacy_record(dict(row), find_pdf)
                if paper:
                    upsert(conn, paper, saved=True, overwrite=("legacy_pdf",) if paper["exact_pdf"] else False)
                    found["database"] += 1
            if "doi_cache" in tables:
                for row in source.execute("SELECT metadata FROM doi_cache"):
                    paper = crossref_record(json.loads(row["metadata"]))
                    if paper:
                        upsert(conn, paper, overwrite=False)
            for report in reports:
                for row in old_reports(Path(report)):
                    paper = legacy_record(row, find_pdf)
                    if paper:
                        upsert(conn, paper, saved=True, overwrite=("legacy_pdf",) if paper["exact_pdf"] else False)
                        found["reports"] += 1
            if include_cache and "dblp_cache" in tables:
                counts = {}
                if "citation_cache" in tables:
                    counts = {doi(value): number for value, number in
                              source.execute("SELECT doi,citations FROM citation_cache") if
                              isinstance(number, int) and number >= 0}
                    counts.pop(None, None)
                seen = set()
                for row in source.execute("SELECT results FROM dblp_cache"):
                    hits = json.loads(row["results"]).get("result", {}).get("hits", {}).get("hit") or []
                    for hit in hits if isinstance(hits, list) else [hits]:
                        info = hit.get("info") or {}
                        key = info.get("key")
                        if not key or key in seen:
                            continue
                        seen.add(key)
                        paper = dblp_record(info)
                        if paper:
                            paper["legacy_citations"] = counts.get(paper["doi"])
                            candidate = find_record_pdf(paper, find_pdf)
                            if candidate:
                                paper["legacy_pdf"] = candidate
                            upsert(conn, paper, saved=bool(candidate), overwrite=("legacy_pdf",) if candidate else False)
                            found["cached_hits"] += 1
            if "read_papers" in tables:
                state["readPapers"] = list(state.get("readPapers", [])) + [
                    row["doi"] for row in source.execute("SELECT doi FROM read_papers")
                ]
            found["annotations"], found["unmatched_annotations"] = import_state(conn, state)
            # Update planner statistics after a bulk load.
            conn.execute("ANALYZE")
    finally:
        source.close()
    return found
