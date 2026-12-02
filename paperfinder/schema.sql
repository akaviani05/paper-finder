PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY,
    doi TEXT UNIQUE, dblp_key TEXT UNIQUE, arxiv TEXT UNIQUE, local_key TEXT UNIQUE,
    title TEXT NOT NULL, authors TEXT NOT NULL DEFAULT "", year INTEGER,
    venue TEXT NOT NULL DEFAULT "", venue_key TEXT, url TEXT, abstract TEXT NOT NULL DEFAULT "",
    pdf_url TEXT, legacy_pdf TEXT, pdf_cached TEXT,
    s2 INTEGER, legacy_citations INTEGER, crossref INTEGER,
    citations INTEGER GENERATED ALWAYS AS (coalesce(s2, legacy_citations, crossref)) STORED,
    saved INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT "unread"
        CHECK (status IN ("unread", "reading", "finished")),
    liked INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT "",
    added TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS papers_library ON papers(saved, citations DESC, id);
CREATE INDEX IF NOT EXISTS papers_status ON papers(saved, status, id);
CREATE INDEX IF NOT EXISTS papers_venue ON papers(venue_key, saved, id);
CREATE INDEX IF NOT EXISTS papers_year ON papers(year DESC, id);
CREATE TABLE IF NOT EXISTS tags (
    name TEXT PRIMARY KEY COLLATE NOCASE, color TEXT
);
CREATE TABLE IF NOT EXISTS paper_tags (
    paper_id INTEGER REFERENCES papers ON DELETE CASCADE,
    tag TEXT COLLATE NOCASE REFERENCES tags(name), PRIMARY KEY(paper_id, tag)
);
CREATE INDEX IF NOT EXISTS paper_tags_name ON paper_tags(tag, paper_id);
CREATE TABLE IF NOT EXISTS sync_workspaces (
    id INTEGER PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS sync_papers (
    workspace INTEGER NOT NULL REFERENCES sync_workspaces ON DELETE CASCADE,
    paper_id INTEGER NOT NULL REFERENCES papers ON DELETE CASCADE,
    saved INTEGER NOT NULL DEFAULT 0, liked INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'unread' CHECK (status IN ('unread', 'reading', 'finished')),
    notes TEXT NOT NULL DEFAULT '', added TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(workspace, paper_id)
);
CREATE INDEX IF NOT EXISTS sync_papers_library ON sync_papers(workspace, saved, paper_id);
CREATE TABLE IF NOT EXISTS sync_tags (
    workspace INTEGER NOT NULL, paper_id INTEGER NOT NULL, name TEXT NOT NULL COLLATE NOCASE,
    color TEXT, PRIMARY KEY(workspace, paper_id, name),
    FOREIGN KEY(workspace, paper_id) REFERENCES sync_papers ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS sync_tags_name ON sync_tags(workspace, name, paper_id);
CREATE TABLE IF NOT EXISTS relations (
    prior INTEGER REFERENCES papers ON DELETE CASCADE,
    future INTEGER REFERENCES papers ON DELETE CASCADE,
    PRIMARY KEY(prior, future), CHECK(prior <> future)
);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY, label TEXT NOT NULL COLLATE NOCASE UNIQUE,
    provider TEXT NOT NULL, query TEXT NOT NULL, year_from INTEGER, year_to INTEGER
);
CREATE TABLE IF NOT EXISTS source_papers (
    source_id INTEGER REFERENCES sources ON DELETE CASCADE,
    paper_id INTEGER REFERENCES papers ON DELETE CASCADE,
    PRIMARY KEY(source_id, paper_id)
);
CREATE TABLE IF NOT EXISTS http_cache (
    key TEXT PRIMARY KEY, body TEXT NOT NULL, fetched INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_throttle (
    provider TEXT PRIMARY KEY, next_request REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, params TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT "queued", message TEXT NOT NULL DEFAULT "",
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    workspace INTEGER REFERENCES sync_workspaces
);
CREATE TABLE IF NOT EXISTS job_papers (
    job_id INTEGER REFERENCES jobs ON DELETE CASCADE,
    paper_id INTEGER REFERENCES papers ON DELETE CASCADE,
    PRIMARY KEY(job_id,paper_id)
);
CREATE TABLE IF NOT EXISTS job_citation_counts (
    job_id INTEGER PRIMARY KEY REFERENCES jobs ON DELETE CASCADE,
    semantic_scholar INTEGER NOT NULL,
    crossref INTEGER NOT NULL,
    failed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS migrations (key TEXT PRIMARY KEY);
CREATE VIRTUAL TABLE IF NOT EXISTS paper_search USING fts5(
    title, authors, venue, doi, abstract, content=papers, content_rowid=id,
    tokenize="unicode61 remove_diacritics 2", prefix="2 3"
);
CREATE TRIGGER IF NOT EXISTS paper_search_add AFTER INSERT ON papers BEGIN
    INSERT INTO paper_search(rowid,title,authors,venue,doi,abstract)
    VALUES(new.id,new.title,new.authors,new.venue,new.doi,new.abstract);
END;
CREATE TRIGGER IF NOT EXISTS paper_search_edit AFTER UPDATE OF title, authors, venue, doi, abstract ON papers
WHEN (old.title,old.authors,old.venue,old.doi,old.abstract) IS NOT
     (new.title,new.authors,new.venue,new.doi,new.abstract)
BEGIN
    INSERT INTO paper_search(paper_search,rowid,title,authors,venue,doi,abstract)
    VALUES("delete",old.id,old.title,old.authors,old.venue,old.doi,old.abstract);
    INSERT INTO paper_search(rowid,title,authors,venue,doi,abstract)
    VALUES(new.id,new.title,new.authors,new.venue,new.doi,new.abstract);
END;
