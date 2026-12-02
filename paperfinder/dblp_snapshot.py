"""Build and query a local bibliographic index from a DBLP XML snapshot."""
import gzip
import json
import re
import shlex
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote
from xml.parsers import expat

from .model import STREAM, dblp_record, integer, search_terms
from .store import writable_path

CHUNK_SIZE = 1024 * 1024
BATCH_SIZE = 10_000
SCHEMA_VERSION = 1
RECORDS = {"article", "inproceedings", "incollection", "book", "phdthesis", "mastersthesis"}
FIELDS = {"title", "author", "editor", "year", "journal", "booktitle", "ee"}
DTD_FILENAME = re.compile(r"dblp(?:-\d{4}-\d{2}-\d{2})?\.dtd")
FILTER = re.compile(r"([a-z]+):(.*)", re.I)
SQL = """
    CREATE TABLE works (
        id INTEGER PRIMARY KEY, key TEXT NOT NULL, stream TEXT,
        year INTEGER, title TEXT NOT NULL, authors TEXT NOT NULL,
        venue TEXT NOT NULL, editions TEXT
    );
    CREATE TABLE snapshot (source TEXT NOT NULL);
"""
SEARCH_SQL = """
    CREATE INDEX works_stream_year ON works(stream, year DESC, id);
    CREATE INDEX works_year ON works(year DESC, id);
    CREATE VIRTUAL TABLE work_search USING fts5(
        title, authors, venue, content=works, content_rowid=id, tokenize='unicode61 remove_diacritics 2'
    );
    INSERT INTO work_search(work_search) VALUES ('rebuild');
"""


def default_snapshot(directory):
    dated = sorted(path for path in directory.glob("dblp-????-??-??.xml.gz") if path.is_file())
    if dated:
        return dated[-1]
    undated = directory / "dblp.xml.gz"
    return undated if undated.is_file() else None


def read_snapshot(path, consume):
    """Stream publication rows, resolving only the declared companion DTD."""
    parser = expat.ParserCreate()
    parser.buffer_text = True
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_ALWAYS)
    declared_dtd = None
    depth = 0
    key = None
    field = None
    values = {}
    chunks = []
    root = None

    def declare(name, system_id, public_id, has_internal_subset):
        nonlocal declared_dtd
        if (name != "dblp" or public_id or has_internal_subset or not system_id
                or not DTD_FILENAME.fullmatch(system_id)):
            raise ValueError("Expected DBLP's local companion DTD.")
        declared_dtd = system_id

    def external(context, base, system_id, public_id):
        if context is not None or not declared_dtd or system_id != declared_dtd or public_id:
            return 0
        dtd = path.with_name(system_id)
        if not dtd.is_file():
            raise ValueError(f"Place the companion {system_id} beside {path.name}.")
        child = parser.ExternalEntityParserCreate(context)
        # The companion schema needs no other resources.
        child.ExternalEntityRefHandler = lambda *args: 0
        with dtd.open("rb") as stream:
            child.ParseFile(stream)
        return 1

    def start(name, attrs):
        nonlocal depth, key, field, root
        depth += 1
        if depth == 1:
            root = name
            if name != "dblp":
                raise ValueError("The XML root must be <dblp>.")
        elif depth == 2:
            key = attrs.get("key") if name in RECORDS else None
        elif depth == 3 and key and name in FIELDS:
            field = name

    def characters(text):
        if field:
            chunks.append(text)

    def end(name):
        nonlocal depth, key, field
        if depth == 3 and field:
            value = " ".join("".join(chunks).split())
            if value:
                values.setdefault(field, []).append(value)
            chunks.clear()
            field = None
        elif depth == 2 and key:
            if "title" in values:
                parts = key.split("/", 2)
                stream = "/".join(parts[:2]).casefold() if parts[0] in ("conf", "journals") else None
                year = next((int(year) for year in values.get("year", ())
                             if len(year) == 4 and year.isascii() and year.isdecimal()), None)
                editions = values.get("ee")
                consume((
                    key, stream, year, values["title"][0],
                    ", ".join(values.get("author") or values.get("editor", ())),
                    " / ".join(values.get("journal") or values.get("booktitle", ())),
                    json.dumps(editions, ensure_ascii=False, separators=(",", ":")) if editions else None,
                ))
            values.clear()
            key = None
        depth -= 1

    parser.StartDoctypeDeclHandler = declare
    parser.ExternalEntityRefHandler = external
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    opener = gzip.open if path.suffix == ".gz" else open
    try:
        with opener(path, "rb") as stream:
            while block := stream.read(CHUNK_SIZE):
                parser.Parse(block, False)
            parser.Parse(b"", True)
    except expat.ExpatError as error:
        raise ValueError(f"Could not parse {path.name}: {error}.") from error
    if root is None:
        raise ValueError("The DBLP snapshot is empty.")


def search_filters(query, start, end):
    conditions, params, terms = [], [], []

    def stream_filter(key):
        conditions.append("w.stream=?")
        params.append(key.casefold())

    def text_filter(value, column=None):
        words = search_terms(value)
        if not words:
            raise ValueError("Enter words to search in the DBLP snapshot.")
        terms.extend((f'{column} : ' if column else '') + f'"{word}"*' for word in words)

    stream = STREAM.fullmatch(query)
    if stream:
        stream_filter(stream[1])
    else:
        for token in shlex.split(query):
            stream = STREAM.fullmatch(token)
            match = FILTER.fullmatch(token)
            if stream:
                stream_filter(stream[1])
            elif not match:
                text_filter(token)
            else:
                name, value = match[1].casefold(), match[2]
                if name == "year":
                    year = integer(value, minimum=1, maximum=3000)
                    if year is None:
                        raise ValueError("Give year: a publication year.")
                    conditions.append("w.year=?")
                    params.append(year)
                elif name in ("author", "title", "venue", "conf", "journal"):
                    if name in ("conf", "journal"):
                        prefix = "conf/" if name == "conf" else "journals/"
                        if re.fullmatch(r"[a-z0-9_-]+", value, re.I):
                            conditions.append("(w.stream=? OR (w.stream LIKE ? AND w.venue=? COLLATE NOCASE))")
                            params.extend((prefix + value.casefold(), prefix + "%", value))
                            continue
                        conditions.append("w.stream LIKE ?")
                        params.append(prefix + "%")
                    text_filter(value, {"author": "authors", "title": "title"}.get(name, "venue"))
                else:
                    raise ValueError(f"The local DBLP snapshot does not support {name}: filters.")
    if start is not None:
        conditions.append("w.year>=?")
        params.append(start)
    if end is not None:
        conditions.append("w.year<=?")
        params.append(end)
    if terms:
        conditions.append("work_search MATCH ?")
        params.append(" AND ".join(terms))
    return conditions, params, bool(terms)


class Snapshot:
    def __init__(self, path, index_directory):
        self.path = Path(path).expanduser().resolve()
        if not self.path.is_file():
            raise ValueError(f"DBLP snapshot does not exist: {self.path}")
        self.index = writable_path(index_directory / f"{self.path.name}.index.sqlite3")

    def fingerprint(self):
        stat = self.path.stat()
        return json.dumps([SCHEMA_VERSION, str(self.path), stat.st_size, stat.st_mtime_ns])

    def ready(self, fingerprint):
        if not self.index.is_file():
            return False
        try:
            with closing(self.connect()) as conn:
                return conn.execute("SELECT source FROM snapshot").fetchone() == (fingerprint,)
        except sqlite3.DatabaseError:
            return False

    def connect(self):
        return sqlite3.connect(self.index.as_uri() + "?mode=ro", uri=True)

    def ensure(self, progress):
        fingerprint = self.fingerprint()
        if self.ready(fingerprint):
            return
        self.index.parent.mkdir(parents=True, exist_ok=True)
        # An empty SQLite database supplies a cross-process lock. The search
        # index is published by rename only after the bulk load has committed.
        with closing(sqlite3.connect(str(self.index) + ".lock", timeout=1800)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            if self.ready(fingerprint):
                return
            with tempfile.TemporaryDirectory(prefix=".dblp-build-", dir=self.index.parent) as temp:
                staging = Path(temp) / "index.sqlite3"
                self.build(staging, fingerprint, progress)
                if self.fingerprint() != fingerprint:
                    raise ValueError("The DBLP snapshot changed while it was being indexed. Retry the search.")
                staging.replace(self.index)

    def build(self, staging, fingerprint, progress):
        rows = []
        total = 0
        progress(f"Building the local DBLP index for {self.path.name}")
        with closing(sqlite3.connect(staging)) as conn:
            conn.execute("PRAGMA journal_mode=OFF")
            conn.execute("PRAGMA synchronous=OFF")
            conn.execute("PRAGMA cache_size=-98304")
            conn.executescript(SQL)

            def flush():
                nonlocal total
                conn.executemany("INSERT INTO works(key,stream,year,title,authors,venue,editions) "
                                 "VALUES (?,?,?,?,?,?,?)", rows)
                total += len(rows)
                rows.clear()
                if total and total % 1_000_000 == 0:
                    progress(f"Indexing local DBLP · {total:,} publications read")

            def consume(row):
                rows.append(row)
                if len(rows) == BATCH_SIZE:
                    flush()

            read_snapshot(self.path, consume)
            flush()
            if not total:
                raise ValueError("The DBLP snapshot contains no publication records.")
            progress(f"Building search indexes for {total:,} DBLP publications")
            conn.commit()
            conn.executescript(SEARCH_SQL)
            conn.execute("INSERT INTO snapshot VALUES (?)", (fingerprint,))
            conn.execute("ANALYZE")
            conn.commit()

    def search(self, query, start, end, limit, progress):
        conditions, params, text = search_filters(query, start, end)
        self.ensure(progress)
        tables = "work_search JOIN works w ON w.id=work_search.rowid" if text else "works w"
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        order = "rank, w.year DESC, w.id" if text else "w.year DESC, w.id"
        with closing(self.connect()) as conn:
            rows = conn.execute(f"""
                SELECT w.key,w.year,w.title,w.authors,w.venue,w.editions
                FROM {tables}{where} ORDER BY {order} LIMIT ?
            """, (*params, limit)).fetchall()
        papers = []
        for key, year, title, authors, venue, editions in rows:
            paper = dblp_record({"key": key, "year": year, "title": title, "venue": venue,
                                 "ee": json.loads(editions) if editions else (),
                                 "url": "https://dblp.org/rec/" + quote(key, safe="/")})
            paper.update(title=title, authors=authors)
            papers.append(paper)
        return papers
