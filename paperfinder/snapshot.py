"""Export a portable GitHub Pages library with no server dependencies."""
import shutil
import tempfile
from pathlib import Path

from .store import PROJECT, json_text, writable_path

WEB = PROJECT / "web"
ASSETS = ("index.html", "styles.css", "app.js", "data.js", "icons.js", "favicon.svg",
          "inter.woff2", "inter-display.woff2", "font-license.txt", "icon-license.txt")


def build(store, destination, *, include_state=False):
    destination = writable_path(destination)
    if destination.exists():
        raise ValueError("Choose a new directory for the static export.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with store.connection() as conn:
        rows = [dict(row) for row in conn.execute("""
            SELECT id,doi,arxiv,title,authors,year,venue,venue_key,url,abstract,pdf_url,
                   citations,CASE WHEN s2 IS NOT NULL THEN 'Semantic Scholar'
                     WHEN legacy_citations IS NOT NULL THEN 'Legacy snapshot'
                     WHEN crossref IS NOT NULL THEN 'Crossref' END AS citation_source,
                   added,saved FROM papers WHERE saved=1
        """)]
        sources = [dict(row) for row in conn.execute("SELECT * FROM sources ORDER BY id")]
        membership = {}
        for source_id, paper_id in conn.execute("""
            SELECT sp.source_id,sp.paper_id FROM source_papers sp JOIN papers p ON p.id=sp.paper_id WHERE p.saved=1
        """):
            membership.setdefault(paper_id, []).append(source_id)
        for row in rows:
            row["source_ids"] = membership.get(row["id"], [])
            row.update(status="unread", liked=0, notes="", tags=[], related=[])
            row["cached_pdf"] = False
    if include_state:
        saved_ids = {row["id"] for row in rows}
        for row in rows:
            paper = store.paper(row["id"])
            row.update({key: paper[key] for key in ("status", "liked", "notes", "tags", "related")})
            row["related"] = [ref for ref in row["related"] if ref["id"] in saved_ids]
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        staging = Path(temp) / "site"
        staging.mkdir()
        for asset in ASSETS:
            shutil.copyfile(WEB / asset, staging / asset)
        (staging / "runtime.json").write_text(json_text({"mode": "static", "offline": True}), encoding="utf-8")
        (staging / "library.json").write_text(json_text({"papers": rows, "sources": sources}), encoding="utf-8")
        (staging / ".nojekyll").touch()
        staging.rename(destination)
    return len(rows)
