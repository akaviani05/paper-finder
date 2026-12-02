"""Workflows used by the web server and command-line client."""
import time
from uuid import uuid4

from .downloads import cache_pdf
from .model import arxiv, arxiv_from_doi, crossref_record, doi, doi_url, http_url, integer, venue_info
from .providers import DAY, ProviderError, discovery_options, scholar_id
from .store import bounded_text


def paper_input(data):
    title = bounded_text(data.get("title", ""), 500, "Title")
    raw_doi = bounded_text(data.get("doi", ""), 600, "DOI")
    raw_arxiv = bounded_text(data.get("arxiv", ""), 150, "arXiv ID")
    identifier = doi(raw_doi)
    preprint = arxiv(raw_arxiv) or arxiv_from_doi(identifier)
    if (raw_doi and not identifier) or (raw_arxiv and not arxiv(raw_arxiv)):
        raise ValueError("Check the DOI or arXiv identifier.")
    if not title and not identifier:
        raise ValueError("Enter a title or a DOI.")
    urls = {}
    for key in ("url", "pdf_url"):
        value = bounded_text(data.get(key, ""), 2000, "URL")
        if value and not http_url(value):
            raise ValueError("Enter a valid website or PDF URL.")
        urls[key] = value or None
    year = integer(data.get("year"), minimum=1, maximum=3000)
    venue, key = venue_info(bounded_text(data.get("venue", ""), 250, "Venue"), year)
    return {
        "title": title, "doi": identifier, "arxiv": preprint,
        "authors": bounded_text(data.get("authors", ""), 2000, "Authors"),
        "venue": venue, "venue_key": key, "year": year, **urls,
    }


def add_paper(store, client, data):
    paper = paper_input(data)
    if not paper["title"]:
        return add_by_doi(store, client, paper["doi"])
    paper["url"] = paper["url"] or (doi_url(paper["doi"]) if paper["doi"] else None)
    if not paper["doi"] and not paper["arxiv"]:
        paper["local_key"] = str(uuid4())
    if paper["arxiv"]:
        paper["url"] = paper["url"] or f"https://arxiv.org/abs/{paper['arxiv']}"
        paper["pdf_url"] = paper["pdf_url"] or f"https://arxiv.org/pdf/{paper['arxiv']}"
    return store.add([paper], saved=True, overwrite=False)[0]


def add_by_doi(store, client, identifier):
    with store.connection() as conn:
        row = conn.execute("SELECT id FROM papers WHERE doi=?", (identifier,)).fetchone()
    if row:
        store.change(row["id"], {"saved": True})
        return row["id"]
    return store.add([client.by_doi(identifier)], saved=True, overwrite=False)[0]


def add_dois(store, client, identifiers):
    with store.connection() as conn:
        found = {}
        for offset in range(0, len(identifiers), 500):
            batch = identifiers[offset:offset + 500]
            slots = ",".join("?" for _ in batch)
            found.update((row["doi"], row["id"]) for row in conn.execute(
                f"SELECT doi,id FROM papers WHERE doi IN ({slots})", batch))
    store.finish_discovery(list(found.values()), None, save=True)
    missing = [identifier for identifier in identifiers if identifier not in found]
    failures = {}
    try:
        records = client.crossref_ids(missing)
    except ProviderError as error:
        # Keep successes from prior batches even when the provider stops.
        cache = store.cache_entries(["doi:" + identifier for identifier in missing])
        records = {identifier: result[0]["message"] if result[0] else None
                   for identifier in missing if (result := cache.get("doi:" + identifier))}
        failures.update((identifier, str(error)) for identifier in missing if identifier not in records)
    for identifier in missing:
        item = records.get(identifier)
        paper = crossref_record(item) if item else None
        if paper:
            found[identifier] = store.add([paper], saved=True, overwrite=False)[0]
        elif identifier not in failures:
            failures[identifier] = "No local metadata." if client.offline else "No Crossref metadata."
    return found, failures


def discover(store, client, options, *, source=None, progress=lambda message: None, job_id=None):
    options = discovery_options(options, local_dblp=bool(client.local_dblp))
    provider = options["provider"]
    query, start, end, limit = (options[key] for key in ("query", "year_from", "year_to", "limit"))
    if provider == "dblp":
        progress("Searching the local DBLP snapshot" if client.local_dblp else "Searching DBLP")
        papers = client.dblp(query, start, end, limit, progress=progress)
    else:
        progress("Searching Crossref")
        papers = client.crossref(query, start, end, limit, venue=source is not None)
    definition = (provider, query, start, end) if source is not None else None
    records = store.add(papers, source=source, source_definition=definition, overwrite=("crossref",), unique=False)
    ids = list(dict.fromkeys(paper_id for paper_id in records if paper_id is not None))
    detail = {}
    citation_counts = None
    if options["enrich"]:
        detail = client.enrich(papers, progress=progress, fallback=provider == "dblp")
        detail["semantic_scholar_matched"] = detail.pop("matched")
        semantic = {paper_id for paper_id, paper in zip(records, papers)
                    if paper_id is not None and paper.get("s2") is not None}
        crossref = {paper_id for paper_id, paper in zip(records, papers)
                    if paper_id is not None and paper.get("crossref") is not None} - semantic
        detail["citations_missing"] = len(ids) - len(semantic) - len(crossref)
        if provider == "dblp":
            citation_counts = {"semantic_scholar": len(semantic), "crossref": len(crossref),
                               "failed": detail["citations_missing"]}
        store.add(papers, overwrite=("s2", "crossref"))
    count = store.finish_discovery(ids, job_id, threshold=options["cited"], save=options["save"],
                                   citation_counts=citation_counts)
    if detail.get("rate_limit_exhausted"):
        raise ProviderError(detail["warning"], 429)
    result = {"discovered": len(ids), "matched": count, "saved": count if options["save"] else 0}
    return result | detail


def refresh_citations(store, client, *, limit=500, scope="library", force=False, progress=None):
    if scope not in ("library", "catalog"):
        raise ValueError("Choose library or catalog for citation refresh.")
    condition, params = "", ()
    if scope == "library":
        if store.workspace is None:
            condition = "AND saved=1"
        else:
            condition = "AND id IN (SELECT paper_id FROM sync_papers WHERE workspace=? AND saved=1)"
            params = (store.workspace,)
    if not force:
        condition += " AND s2 IS NULL"
    with store.connection() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT id,doi,arxiv,pdf_url,crossref FROM papers WHERE (doi IS NOT NULL OR arxiv IS NOT NULL) "
            f"{condition} ORDER BY id", params
        )]
    if not force:
        cached = store.cache_entries(["s2:" + scholar_id(row) for row in rows])
        # Fresh null results are skipped too, so each pass can advance to new
        # records even when one batch contains many unindexed papers.
        def due(row):
            hit = cached.get("s2:" + scholar_id(row))
            return not hit or hit[0] is not None or time.time() - hit[1] >= 7 * DAY

        rows = [row for row in rows if due(row)]
    columns = ("s2", "crossref")
    rows = rows[:limit]
    result = client.enrich(rows, force=force, progress=progress, fallback=True)
    with store.connection(write=True) as conn:
        for paper in rows:
            for column in columns:
                if paper.get(column) is not None:
                    conn.execute(f"UPDATE papers SET {column}=? WHERE id=?", (paper[column], paper["id"]))
            if paper.get("pdf_url"):
                conn.execute("UPDATE papers SET pdf_url=? WHERE id=? AND pdf_url IS NULL",
                             (paper["pdf_url"], paper["id"]))
            if paper.get("arxiv"):
                conn.execute("UPDATE OR IGNORE papers SET arxiv=? WHERE id=? AND arxiv IS NULL",
                             (paper["arxiv"], paper["id"]))
    return result


def perform_job(store, client, job_id, kind, data, progress):
    if kind == "pdf":
        cache_pdf(store, client, data["paper_id"])
        return "PDF is ready to open."
    if kind == "doi":
        paper_id = add_by_doi(store, client, data["doi"])
        store.finish_discovery([paper_id], job_id)
        return "Paper added to the library."
    if kind == "citations":
        result = refresh_citations(store, client, limit=data["limit"], scope=data["scope"],
                                   force=data["force"], progress=progress)
        if result["warning"]:
            raise ProviderError(result["warning"])
        return f"{result['matched']:,} of {result['identifiers']:,} identifiers matched."
    result = discover(store, client, data, source=data.get("source"), progress=progress, job_id=job_id)
    message = f"{result['matched']:,} of {result['discovered']:,} papers matched."
    if result["saved"]:
        message += f" {result['saved']:,} saved to the library."
    if result.get("warning"):
        message += " " + result["warning"]
        if result["citations_missing"]:
            raise ProviderError(message)
    return message
