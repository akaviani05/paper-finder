"""SQLite catalog, library, request cache, and durable job queue."""
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from copy import copy
from hashlib import sha256
from pathlib import Path

from .model import http_url, integer, normalize_dblp_query, search_terms

PACKAGE = Path(__file__).resolve().parent
PROJECT = PACKAGE.parent
LEGACY_ROOT = PROJECT.parent
IN_LEGACY_WORKSPACE = (LEGACY_ROOT / "finder.py").is_file() and (LEGACY_ROOT / "paper_cache.db").is_file()
STATUSES = ("unread", "reading", "finished")
IDENTIFIERS = ("doi", "dblp_key", "arxiv", "local_key")
METADATA = IDENTIFIERS + (
    "title", "authors", "year", "venue", "venue_key", "url", "abstract",
    "pdf_url", "legacy_pdf", "s2", "legacy_citations", "crossref",
)
ORDER = {
    "citations": "p.citations DESC NULLS LAST, p.year DESC",
    "newest": "p.year DESC NULLS LAST, p.citations DESC",
    "oldest": "p.year ASC NULLS LAST, p.citations DESC",
    "title": "p.title COLLATE NOCASE",
    "added": "p.added DESC, p.id DESC",
}
LOCAL_DBLP_JOB = "kind='discover' AND json_extract(params,'$.provider')='dblp'"
SYNC_TOKEN = re.compile(r"pf_[A-Za-z0-9_-]{43}")


def writable_path(path):
    resolved = Path(path).expanduser().resolve()
    if IN_LEGACY_WORKSPACE and resolved.is_relative_to(LEGACY_ROOT) and not resolved.is_relative_to(PROJECT):
        raise ValueError("Choose an output path inside modern/ or outside the legacy repository.")
    return resolved


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def bounded_text(value, size, label):
    if not isinstance(value, str) or len(value) > size:
        raise ValueError(f"{label} must be text of at most {size:,} characters.")
    return value.strip()


def upsert(conn, paper, *, saved=False, overwrite=True):
    """Match stable identifiers only. Keep distinct publication DOIs separate."""
    stable = {key: paper[key] for key in IDENTIFIERS if paper.get(key)}
    if not stable:
        raise ValueError("A paper needs an identifier.")
    predicate = " OR ".join(f"{key}=?" for key in stable)
    matches = conn.execute(f"SELECT * FROM papers WHERE {predicate}", tuple(stable.values())).fetchall()
    # DOI takes precedence. A proceedings DOI and a preprint can share an arXiv
    # ID, but two distinct publication DOIs must keep their own reading state.
    matches.sort(key=lambda row: (row["doi"] != stable.get("doi"), row["dblp_key"] != stable.get("dblp_key")))
    match = next((row for row in matches if not (
        row["doi"] and stable.get("doi") and row["doi"] != stable["doi"]
    )), None)
    taken = [row for row in matches if match is None or row["id"] != match["id"]]
    data = {key: paper[key] for key in METADATA if paper.get(key) not in (None, "")}
    for key, value in stable.items():
        if any(row[key] == value for row in taken):
            data.pop(key, None)
    if match is None:
        if not any(key in data for key in IDENTIFIERS):
            return None
        data["saved"] = int(saved)
        if paper.get("added"):
            data["added"] = paper["added"]
        fields = ",".join(data)
        slots = ",".join("?" for _ in data)
        return conn.execute(f"INSERT INTO papers ({fields}) VALUES ({slots})", tuple(data.values())).lastrowid

    # Competing imports fill in missing fields. Explicit provider refreshes can
    # replace bibliographic values, while library state lives in separate columns.
    replaceable = set(METADATA) - set(IDENTIFIERS) if overwrite is True else set(overwrite or ())
    changes = {key: value for key, value in data.items() if match[key] != value and
               (match[key] in (None, "") or key in replaceable)}
    if saved and not match["saved"]:
        changes["saved"] = 1
        changes["added"] = paper.get("added") or conn.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
    if changes:
        assignments = ",".join(f"{key}=?" for key in changes)
        conn.execute(f"UPDATE papers SET {assignments} WHERE id=?", (*changes.values(), match["id"]))
    return match["id"]


class Store:
    def __init__(self, path):
        self.workspace = None
        self.path = writable_path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.pdf_dir = self.path.with_suffix(".pdfs")
        with self.connection() as conn:
            conn.executescript((PACKAGE / "schema.sql").read_text())
        with self.connection(write=True) as conn:
            if "workspace" not in {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}:
                conn.execute("ALTER TABLE jobs ADD COLUMN workspace INTEGER REFERENCES sync_workspaces")
            conn.execute("CREATE INDEX IF NOT EXISTS jobs_workspace ON jobs(workspace, id)")

    def create_browser_workspace(self):
        return self._create_workspace(copy_saved=True)

    def create_sync(self, *, copy_library=False):
        return self._create_workspace(copy_library=copy_library)

    def _create_workspace(self, *, copy_saved=False, copy_library=False):
        token = "pf_" + secrets.token_urlsafe(32)
        with self.connection(write=True) as conn:
            workspace = conn.execute("INSERT INTO sync_workspaces(token_hash) VALUES (?)",
                                     (sha256(token.encode()).hexdigest(),)).lastrowid
            if copy_saved:
                conn.execute("""
                    INSERT INTO sync_papers(workspace,paper_id,saved,added)
                    SELECT ?,id,1,added FROM papers WHERE saved=1
                """, (workspace,))
            elif copy_library and self.workspace is None:
                conn.execute("""
                    INSERT INTO sync_papers(workspace,paper_id,saved,liked,status,notes,added)
                    SELECT ?,id,saved,liked,status,notes,added FROM papers
                    WHERE saved=1 OR liked=1 OR status<>'unread' OR notes<>'' OR
                        id IN (SELECT paper_id FROM paper_tags)
                """, (workspace,))
                conn.execute("""
                    INSERT INTO sync_tags(workspace,paper_id,name,color)
                    SELECT ?,pt.paper_id,t.name,t.color FROM paper_tags pt JOIN tags t ON t.name=pt.tag
                """, (workspace,))
            elif copy_library:
                conn.execute("""
                    INSERT INTO sync_papers(workspace,paper_id,saved,liked,status,notes,added)
                    SELECT ?,paper_id,saved,liked,status,notes,added FROM sync_papers WHERE workspace=?
                """, (workspace, self.workspace))
                conn.execute("""
                    INSERT INTO sync_tags(workspace,paper_id,name,color)
                    SELECT ?,paper_id,name,color FROM sync_tags WHERE workspace=?
                """, (workspace, self.workspace))
        return token

    def workspace_for_token(self, token):
        if not SYNC_TOKEN.fullmatch(token):
            return None
        with self.connection() as conn:
            row = conn.execute("SELECT id FROM sync_workspaces WHERE token_hash=?",
                               (sha256(token.encode()).hexdigest(),)).fetchone()
            return row["id"] if row else None

    def for_workspace(self, workspace):
        store = copy(self)
        store.workspace = workspace
        return store

    def save_synced(self, conn, ids):
        conn.executemany("""
            INSERT INTO sync_papers(workspace,paper_id,saved) VALUES (?,?,1)
            ON CONFLICT(workspace,paper_id) DO UPDATE SET saved=1,added=CURRENT_TIMESTAMP WHERE saved=0
        """, ((self.workspace, paper_id) for paper_id in ids))

    @contextmanager
    def connection(self, write=False):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            with conn:
                yield conn
        finally:
            conn.close()

    def add(self, records, *, saved=False, source=None, source_definition=None, overwrite=True, unique=True):
        ids = []
        with self.connection(write=True) as conn:
            if source is not None and source_definition is not None:
                current = conn.execute("SELECT provider,query,year_from,year_to FROM sources WHERE id=?",
                                       (source,)).fetchone()
                if current is None or tuple(current) != source_definition:
                    source = None
            for paper in records:
                paper_id = upsert(conn, paper, saved=saved and self.workspace is None, overwrite=overwrite)
                ids.append(paper_id)
                if paper_id is None:
                    continue
                if saved and self.workspace is not None:
                    self.save_synced(conn, (paper_id,))
                if source is not None:
                    conn.execute("INSERT OR IGNORE INTO source_papers VALUES (?,?)", (source, paper_id))
        return list(dict.fromkeys(paper_id for paper_id in ids if paper_id is not None)) if unique else ids

    def list(self, options):
        scope = options.get("scope") or "library"
        sort = options.get("sort") or "citations"
        if scope not in ("library", "catalog", "reading", "finished", "liked", "unread", "source", "job") or sort not in ORDER:
            raise ValueError("Unknown library view or sort order.")
        size = integer(options.get("size"), 25, 1, 100)
        page = integer(options.get("page"), 1, 1)
        words = search_terms(bounded_text(options.get("q", ""), 400, "Search"))[:25]
        conditions, params = [], []
        state_join = ""
        state_params = ()
        saved, liked, status_field, added = "p.saved", "p.liked", "p.status", "p.added"
        if self.workspace is not None:
            state_join = " LEFT JOIN sync_papers s ON s.paper_id=p.id AND s.workspace=?"
            state_params = (self.workspace,)
            saved, liked = "coalesce(s.saved,0)", "coalesce(s.liked,0)"
            status_field, added = "coalesce(s.status,'unread')", "s.added"
        if words:
            conditions.append("paper_search MATCH ?")
            params.append(" AND ".join(f'"{word}"*' for word in words))
        saved_only = scope not in ("catalog", "source", "job")
        if saved_only:
            conditions.append("s.saved=1" if state_join else "p.saved=1")
        if scope in STATUSES:
            conditions.append(f"{status_field}=?")
            params.append(scope)
        if scope == "liked":
            conditions.append(f"{liked}=1")
        if scope == "source":
            source = integer(options.get("source"), minimum=1)
            conditions.append("(p.venue_key=(SELECT substr(query,10,length(query)-10) FROM sources "
                              "WHERE id=? AND provider='dblp' AND query LIKE 'streamid:%:' "
                              "AND (year_from IS NULL OR p.year>=year_from) AND (year_to IS NULL OR p.year<=year_to)) "
                              "OR p.id IN (SELECT paper_id FROM source_papers WHERE source_id=?))")
            params.extend((source, source))
        if scope == "job":
            conditions.append("p.id IN (SELECT paper_id FROM job_papers JOIN jobs ON jobs.id=job_id "
                              "WHERE job_id=? AND workspace IS ?)")
            params.extend((integer(options.get("job"), minimum=1), self.workspace))
        status = options.get("status")
        if status:
            if status not in STATUSES:
                raise ValueError("Unknown reading status.")
            conditions.append(f"{status_field}=?")
            params.append(status)
        for option, clause in (
            ("from", "p.year>=?"), ("to", "p.year<=?"), ("cited", "p.citations>=?"),
        ):
            minimum, maximum = (1, 3000) if option in ("from", "to") else (0, 2**31 - 1)
            value = integer(options.get(option), minimum=minimum, maximum=maximum)
            if value is not None:
                conditions.append(clause)
                params.append(value)
        if options.get("from") and options.get("to") and int(options["from"]) > int(options["to"]):
            raise ValueError("The start year must be before the end year.")
        if options.get("venue"):
            conditions.append("p.venue=? COLLATE NOCASE")
            params.append(options["venue"])
        if options.get("tag"):
            if state_join:
                conditions.append("p.id IN (SELECT paper_id FROM sync_tags WHERE workspace=? AND name=?)")
                params.append(self.workspace)
            else:
                conditions.append("p.id IN (SELECT paper_id FROM paper_tags WHERE tag=?)")
            params.append(options["tag"])
        if options.get("pdf") == "1":
            conditions.append("(p.legacy_pdf IS NOT NULL OR p.pdf_url IS NOT NULL "
                              "OR p.pdf_cached IS NOT NULL)")
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        fields = f"""p.id,p.title,p.authors,p.year,p.venue,p.citations,
                    {status_field} AS status,{liked} AS liked,{saved} AS saved,
                    (p.legacy_pdf IS NOT NULL OR p.pdf_cached IS NOT NULL) AS cached_pdf,
                    (p.pdf_url IS NOT NULL) AS has_pdf"""
        order = f"{ORDER[sort]}, p.id"
        display_order = order.replace("p.added", added)
        with self.connection() as conn:
            if words:
                # Keep FTS first. A paper-first plan can rerun the prefix search for each saved paper.
                # Saved views require a state row, so their workspace join can also use CROSS JOIN.
                match_join = state_join.replace("LEFT JOIN", "CROSS JOIN") if saved_only else state_join
                # Count and sort the same FTS matches, then read the display fields only for the page.
                # OFFSET 0 prevents older SQLite planners from flattening the shared match set.
                extra = {"title": ",p.title", "added": f",{added} AS added"}.get(sort, "")
                rows = conn.execute(f"""
                    WITH matches AS (
                        SELECT p.id,p.citations,p.year{extra}
                        FROM paper_search CROSS JOIN papers AS p ON p.id=paper_search.rowid
                        {match_join}{where}
                        LIMIT -1 OFFSET 0
                    ), total AS (
                        SELECT count(*) AS n FROM matches
                    ), results AS (
                        SELECT p.id FROM matches AS p ORDER BY {order} LIMIT ?
                        OFFSET (SELECT min(?, max(0, (n-1)/?))*? FROM total)
                    )
                    SELECT {fields},total.n FROM total LEFT JOIN results ON TRUE
                    LEFT JOIN papers AS p ON p.id=results.id{state_join} ORDER BY {display_order}
                """, (*state_params, *params, size, page - 1, size, size, *state_params)).fetchall()
                count = rows[0]["n"]
                rows = [{key: row[key] for key in row.keys() if key != "n"}
                        for row in rows if row["id"] is not None]
            else:
                conn.execute("BEGIN")
                count = conn.execute(f"SELECT count(*) FROM papers AS p{state_join}{where}",
                                     (*state_params, *params)).fetchone()[0]
                offset = min(page - 1, max(0, (count - 1) // size)) * size
                rows = [dict(row) for row in conn.execute(f"""
                    SELECT {fields} FROM papers AS p{state_join}{where} ORDER BY {display_order} LIMIT ? OFFSET ?
                """, (*state_params, *params, size, offset))]
            page = min(page, max(1, (count + size - 1) // size))
            return {"items": rows, "count": count, "size": size, "page": page}

    def paper(self, paper_id):
        with self.connection() as conn:
            if self.workspace is not None:
                conn.execute("BEGIN")
            row = conn.execute("""
                SELECT *, CASE WHEN s2 IS NOT NULL THEN 'Semantic Scholar'
                    WHEN legacy_citations IS NOT NULL THEN 'Legacy snapshot'
                    WHEN crossref IS NOT NULL THEN 'Crossref' END AS citation_source
                FROM papers WHERE id=?
            """, (paper_id,)).fetchone()
            if row is None:
                raise LookupError("Paper not found.")
            paper = dict(row)
            paper["cached_pdf"] = bool(paper.pop("legacy_pdf") or paper["pdf_cached"])
            paper.pop("pdf_cached")
            paper.pop("local_key")
            if self.workspace is None:
                tags = conn.execute(
                    "SELECT t.name,t.color FROM paper_tags pt JOIN tags t ON t.name=pt.tag "
                    "WHERE pt.paper_id=? ORDER BY t.name", (paper_id,)
                )
            else:
                keys = (self.workspace, paper_id)
                state = conn.execute("SELECT saved,liked,status,notes,added FROM sync_papers "
                                     "WHERE workspace=? AND paper_id=?", keys).fetchone()
                paper.update(dict(state) if state else dict(saved=0, liked=0, status="unread", notes="", added=None))
                tags = conn.execute("SELECT name,color FROM sync_tags WHERE workspace=? AND paper_id=? "
                                    "ORDER BY name", keys)
            paper["tags"] = [dict(tag) for tag in tags]
            paper["related"] = [dict(related) for related in conn.execute("""
                SELECT id,title,year,'Earlier work' AS relation FROM papers
                    WHERE id IN (SELECT prior FROM relations WHERE future=?)
                UNION ALL
                SELECT id,title,year,'Later work' FROM papers
                    WHERE id IN (SELECT future FROM relations WHERE prior=?)
                ORDER BY year,title
            """, (paper_id, paper_id))]
            return paper

    def change(self, paper_id, patch):
        updates = {}
        for key in ("saved", "liked"):
            if key in patch:
                if type(patch[key]) is not bool:
                    raise ValueError(f"{key} must be true or false.")
                updates[key] = int(patch[key])
        if "status" in patch:
            if patch["status"] not in STATUSES:
                raise ValueError("Unknown reading status.")
            updates["status"] = patch["status"]
        if "notes" in patch:
            updates["notes"] = bounded_text(patch["notes"], 50_000, "Notes")
        if "pdf_url" in patch:
            updates["pdf_url"] = http_url(patch["pdf_url"])
            if patch["pdf_url"] and (not updates["pdf_url"] or len(updates["pdf_url"]) > 2000):
                raise ValueError("Enter a valid PDF URL.")
        tags = patch.get("tags")
        if tags is not None:
            if not isinstance(tags, list) or len(tags) > 40:
                raise ValueError("Use up to 40 tags per paper.")
            tags = list(dict.fromkeys(bounded_text(tag, 80, "Tag") for tag in tags if tag))
        with self.connection(write=True) as conn:
            row = conn.execute("SELECT saved FROM papers WHERE id=?", (paper_id,)).fetchone()
            if row is None:
                raise LookupError("Paper not found.")
            if self.workspace is not None:
                if "pdf_url" in updates:
                    conn.execute("UPDATE papers SET pdf_url=? WHERE id=?", (updates.pop("pdf_url"), paper_id))
                self.change_synced(conn, paper_id, updates, tags)
            else:
                self.change_library(conn, paper_id, row["saved"], updates, tags)
        return self.paper(paper_id)

    def change_library(self, conn, paper_id, saved, updates, tags):
        if updates.get("saved") == 1 and not saved:
            updates["added"] = conn.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
        if updates:
            assignments = ",".join(f"{key}=?" for key in updates)
            conn.execute(f"UPDATE papers SET {assignments} WHERE id=?", (*updates.values(), paper_id))
        if tags is not None:
            conn.execute("DELETE FROM paper_tags WHERE paper_id=?", (paper_id,))
            for name in filter(None, tags):
                conn.execute("INSERT OR IGNORE INTO tags(name) VALUES (?)", (name,))
                conn.execute("INSERT OR IGNORE INTO paper_tags VALUES (?,?)", (paper_id, name))

    def change_synced(self, conn, paper_id, updates, tags):
        if not updates and tags is None:
            return
        keys = (self.workspace, paper_id)
        conn.execute("INSERT OR IGNORE INTO sync_papers(workspace,paper_id) VALUES (?,?)", keys)
        if updates.get("saved") == 1:
            self.save_synced(conn, (paper_id,))
        if updates:
            assignments = ",".join(f"{key}=?" for key in updates)
            conn.execute(f"UPDATE sync_papers SET {assignments} WHERE workspace=? AND paper_id=?",
                         (*updates.values(), *keys))
        if tags is not None:
            previous = {row["name"].lower(): row["color"] for row in conn.execute(
                "SELECT name,color FROM sync_tags WHERE workspace=? AND paper_id=?", keys)}
            conn.execute("DELETE FROM sync_tags WHERE workspace=? AND paper_id=?", keys)
            conn.executemany("INSERT OR IGNORE INTO sync_tags VALUES (?,?,?,?)",
                             ((*keys, name, previous.get(name.lower())) for name in filter(None, tags)))

    def overview(self):
        with self.connection() as conn:
            table, params = "papers WHERE saved=1", ()
            tags_query = "SELECT name FROM tags ORDER BY name"
            if self.workspace is not None:
                table = "sync_papers JOIN papers ON papers.id=paper_id WHERE workspace=? AND sync_papers.saved=1"
                params = (self.workspace,)
                tags_query = "SELECT DISTINCT name FROM sync_tags WHERE workspace=? ORDER BY name"
            state = "papers" if self.workspace is None else "sync_papers"
            counts = dict(conn.execute(f"""
                SELECT count(*) AS library, count(*) FILTER(WHERE {state}.status='reading') AS reading,
                count(*) FILTER(WHERE {state}.status='finished') AS finished,
                count(*) FILTER(WHERE {state}.liked=1) AS liked,
                count(*) FILTER(WHERE pdf_cached IS NOT NULL OR legacy_pdf IS NOT NULL) AS pdfs
                FROM {table}
            """, params).fetchone())
            counts["catalog"] = conn.execute("SELECT count(*) FROM papers").fetchone()[0]
            sources = [dict(row) for row in conn.execute("SELECT * FROM sources ORDER BY id")]
            tags = [row["name"] for row in conn.execute(tags_query, params)]
            return {"counts": counts, "sources": sources, "tags": tags}

    def source(self, data, source_id=None):
        label = bounded_text(data.get("label", ""), 75, "Source name")
        provider = data.get("provider")
        query = bounded_text(data.get("query", ""), 350, "Source query")
        start = integer(data.get("year_from"), minimum=1, maximum=3000)
        end = integer(data.get("year_to"), minimum=1, maximum=3000)
        if not label or not query or provider not in ("dblp", "crossref") or (start and end and start > end):
            raise ValueError("Enter a source name, provider, query, and valid year range.")
        if provider == "dblp":
            query = normalize_dblp_query(query)
        with self.connection(write=True) as conn:
            try:
                if source_id is None:
                    source_id = conn.execute("INSERT INTO sources(label,provider,query,year_from,year_to) "
                                             "VALUES (?,?,?,?,?)", (label, provider, query, start, end)).lastrowid
                else:
                    old = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
                    if old is None:
                        raise LookupError("Source not found.")
                    if (old["provider"], old["query"], old["year_from"], old["year_to"]) != (provider, query, start, end):
                        conn.execute("DELETE FROM source_papers WHERE source_id=?", (source_id,))
                    conn.execute("UPDATE sources SET label=?,provider=?,query=?,year_from=?,year_to=? "
                                          "WHERE id=?", (label, provider, query, start, end, source_id))
            except sqlite3.IntegrityError as error:
                raise ValueError("A source with this name already exists.") from error
            return dict(conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone())

    def seed_sources(self, *, examples=True):
        with self.connection(write=True) as conn:
            initialized = conn.execute("INSERT OR IGNORE INTO migrations VALUES ('default-sources')").rowcount
            if initialized and examples:
                conn.executemany("INSERT OR IGNORE INTO sources(label,provider,query) VALUES (?,'dblp',?)", (
                    ("STOC", "streamid:conf/stoc:"), ("FOCS", "streamid:conf/focs:"),
                    ("SODA", "streamid:conf/soda:"), ("ICALP", "streamid:conf/icalp:"),
                ))
            if conn.execute("INSERT OR IGNORE INTO migrations VALUES ('canonical-source-streams')").rowcount:
                for source in conn.execute("SELECT id,query FROM sources WHERE provider='dblp'"):
                    query = normalize_dblp_query(source["query"])
                    if query != source["query"]:
                        conn.execute("UPDATE sources SET query=? WHERE id=?", (query, source["id"]))

    def get_source(self, source_id):
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
            if row is None:
                raise LookupError("Source not found.")
            return dict(row)

    def cache_entries(self, keys):
        result = {}
        with self.connection() as conn:
            for offset in range(0, len(keys), 500):
                batch = keys[offset:offset + 500]
                slots = ",".join("?" for _ in batch)
                rows = conn.execute(f"SELECT * FROM http_cache WHERE key IN ({slots})", batch)
                result.update((row["key"], (json.loads(row["body"]), row["fetched"])) for row in rows)
        return result

    def cache(self, entries):
        self_time = int(time.time())
        with self.connection(write=True) as conn:
            conn.executemany("INSERT INTO http_cache VALUES (?,?,?) ON CONFLICT(key) "
                             "DO UPDATE SET body=excluded.body,fetched=excluded.fetched",
                             [(key, json_text(body), self_time) for key, body in entries.items()])

    def provider_wait(self, provider, now, interval):
        """Reserve a request slot or return how long to try again."""
        with self.connection(write=True) as conn:
            row = conn.execute("SELECT next_request FROM provider_throttle WHERE provider=?", (provider,)).fetchone()
            if row and row["next_request"] > now:
                return row["next_request"] - now
            conn.execute("INSERT OR REPLACE INTO provider_throttle VALUES (?,?)", (provider, now + interval))
        return 0

    def defer_provider(self, provider, until):
        with self.connection(write=True) as conn:
            conn.execute("""
                INSERT INTO provider_throttle VALUES (?,?)
                ON CONFLICT(provider) DO UPDATE SET next_request=max(next_request,excluded.next_request)
            """, (provider, until))

    def pdf_path(self, paper_id):
        with self.connection() as conn:
            row = conn.execute("SELECT legacy_pdf,pdf_cached FROM papers WHERE id=?", (paper_id,)).fetchone()
        if row is None:
            raise LookupError("Paper not found.")
        if row["pdf_cached"]:
            cached = self.pdf_dir / f"{paper_id}.pdf"
            if cached.is_file():
                return cached
        if row["legacy_pdf"]:
            legacy = Path(row["legacy_pdf"])
            if legacy.is_file():
                return legacy
        return None

    def mark_pdf(self, paper_id):
        with self.connection(write=True) as conn:
            conn.execute("UPDATE papers SET pdf_cached=CURRENT_TIMESTAMP WHERE id=?", (paper_id,))

    def finish_discovery(self, ids, job_id, *, threshold=None, save=False, citation_counts=None):
        with self.connection(write=True) as conn:
            if job_id is not None:
                conn.execute("DELETE FROM job_papers WHERE job_id=?", (job_id,))
                if citation_counts is not None:
                    conn.execute("INSERT OR REPLACE INTO job_citation_counts VALUES (?,?,?,?)", (
                        job_id, citation_counts["semantic_scholar"], citation_counts["crossref"], citation_counts["failed"],
                    ))
            count = 0
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                slots = ",".join("?" for _ in batch)
                matched = conn.execute(
                    f"SELECT id FROM papers WHERE id IN ({slots}) AND (? IS NULL OR citations>=?)",
                    (*batch, threshold, threshold),
                ).fetchall()
                count += len(matched)
                if job_id is not None:
                    conn.executemany("INSERT INTO job_papers VALUES (?,?)",
                                     [(job_id, row["id"]) for row in matched])
                if save:
                    if self.workspace is None:
                        conn.executemany("UPDATE papers SET saved=1,added=CURRENT_TIMESTAMP WHERE id=? AND saved=0",
                                         [(row["id"],) for row in matched])
                    else:
                        self.save_synced(conn, (row["id"] for row in matched))
            return count

    def queue(self, kind, params):
        encoded = json_text(params)
        with self.connection(write=True) as conn:
            job = conn.execute("SELECT id FROM jobs WHERE kind=? AND params=? AND workspace IS ? "
                               "AND state IN ('queued','running')", (kind, encoded, self.workspace)).fetchone()
            return job["id"] if job else conn.execute(
                "INSERT INTO jobs(kind,params,workspace) VALUES (?,?,?)", (kind, encoded, self.workspace)
            ).lastrowid

    def jobs(self):
        with self.connection() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT j.id,j.kind,j.state,j.message,j.created,
                       json_extract(j.params,'$.provider') AS provider,
                       json_extract(j.params,'$.enrich') AS citation_requested,
                       c.semantic_scholar AS citation_semantic_scholar, c.crossref AS citation_crossref,
                       c.failed AS citation_failed,
                       (SELECT count(*) FROM job_papers WHERE job_id=j.id) AS results
                FROM jobs j LEFT JOIN job_citation_counts c ON c.job_id=j.id
                WHERE j.workspace IS ? ORDER BY j.id DESC LIMIT 20
            """, (self.workspace,))]

    def claim(self, *, local_dblp_only=False, include_workspace=False):
        condition = f" AND {LOCAL_DBLP_JOB}" if local_dblp_only else ""
        with self.connection(write=True) as conn:
            row = conn.execute(f"SELECT * FROM jobs WHERE state='queued'{condition} ORDER BY id LIMIT 1").fetchone()
            if row:
                conn.execute("UPDATE jobs SET state='running', message='' WHERE id=?", (row["id"],))
                job = (row["id"], row["kind"], json.loads(row["params"]))
                return (*job, row["workspace"]) if include_workspace else job
        return None

    def job_state(self, job_id, state, message):
        with self.connection(write=True) as conn:
            conn.execute("UPDATE jobs SET state=?,message=? WHERE id=?", (state, message, job_id))

    def recover_jobs(self, *, local_dblp_only=False):
        condition = f" AND {LOCAL_DBLP_JOB}" if local_dblp_only else ""
        with self.connection(write=True) as conn:
            conn.execute(f"UPDATE jobs SET state='queued' WHERE state='running'{condition}")
