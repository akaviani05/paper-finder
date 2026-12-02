"""Command-line entry point. Run from the repository with python -m paperfinder."""
import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .dblp_snapshot import Snapshot, default_snapshot
from .downloads import cache_pdf
from .legacy import migrate
from .model import doi, integer
from .providers import Client, ProviderError
from .service import add_dois, add_paper, discover, refresh_citations
from .setup import setup
from .snapshot import build
from .store import LEGACY_ROOT, PROJECT, Store, json_text, writable_path


def parser():
    cli = argparse.ArgumentParser(prog="paperfinder", description="Search, collect, and read research papers.")
    cli.add_argument("--db", default=os.environ.get("PAPERFINDER_DB", PROJECT / "data/library.sqlite3"),
                     type=Path, help="Workspace SQLite file.")
    cli.add_argument("--offline", action="store_true", help="Disable all outbound requests.")
    dblp = cli.add_mutually_exclusive_group()
    dblp.add_argument("--dblp-xml", type=Path, default=os.environ.get("PAPERFINDER_DBLP_XML"),
                      help="DBLP XML snapshot (.xml or .xml.gz). Defaults to the latest file in data/.")
    dblp.add_argument("--dblp-online", action="store_true", help="Use the public DBLP API instead of the snapshot.")
    proxy_help = "HTTP CONNECT proxy URL, for example http://proxy.example.net:3128."
    delay_help = "Minimum seconds between Semantic Scholar requests."
    cli.add_argument("--proxy", default=os.environ.get("PAPERFINDER_PROXY") or
                     os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"), help=proxy_help)
    cli.add_argument("--s2-delay", type=float, default=os.environ.get("PAPERFINDER_S2_DELAY"), help=delay_help)
    cli.add_argument("--email", default=os.environ.get("PAPERFINDER_EMAIL"),
                     help="Contact email for Crossref and Unpaywall.")
    actions = cli.add_subparsers(dest="command", required=True)

    def command(name, help_text):
        return actions.add_parser(name, help=help_text)

    web = command("serve", "Start the web workspace.")
    web.add_argument("--proxy", default=argparse.SUPPRESS, help=proxy_help)
    web.add_argument("--s2-delay", type=float, default=argparse.SUPPRESS, help=delay_help)
    web.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "0.0.0.0"))
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--public-origin", help="Full origin of a reverse proxy, e.g. https://papers.example.org.")
    installer = command("setup", "Initialize a workspace and optionally download the offline DBLP data.")
    installer.add_argument("--proxy", default=argparse.SUPPRESS, help=proxy_help)
    installer.add_argument("--db", type=Path, default=argparse.SUPPRESS, help="Workspace SQLite file.")
    installer.add_argument("--download-dblp", action=argparse.BooleanOptionalAction, default=None,
                           help="Choose whether to download the local DBLP snapshot.")
    installer.add_argument("--example-sources", action=argparse.BooleanOptionalAction, default=None,
                           help="Choose whether to add sample sources to a new workspace.")
    migration = command("import-legacy", "Copy a legacy SQLite library and its accompanying assets.")
    migration.add_argument("database", type=Path, nargs="?")
    migration.add_argument("--workspace", action="store_true", help="Use the original repository data and reports.")
    migration.add_argument("--report", type=Path, action="append", default=[])
    migration.add_argument("--state", type=Path)
    migration.add_argument("--pdf-dir", type=Path)
    migration.add_argument("--skip-catalog", action="store_true")
    local = command("search", "Search the local SQLite library or discovery catalog.")
    local.add_argument("query", nargs="?", default="")
    local.add_argument("--scope", choices=("library", "catalog", "reading", "finished", "liked"), default="library")
    local.add_argument("--from", dest="from_year", type=int)
    local.add_argument("--to", dest="to_year", type=int)
    local.add_argument("--cited", type=int)
    local.add_argument("--venue")
    local.add_argument("--tag")
    local.add_argument("--sort", choices=("citations", "newest", "oldest", "title", "added"), default="citations")
    local.add_argument("--page", type=int, default=1)
    local.add_argument("--size", type=int, default=25)
    local.add_argument("--json", action="store_true")
    remote = command("discover", "Search DBLP or Crossref and cache results.")
    remote.add_argument("query")
    remote.add_argument("--provider", choices=("dblp", "crossref"), default="dblp")
    remote.add_argument("--from", dest="year_from", type=int)
    remote.add_argument("--to", dest="year_to", type=int)
    remote.add_argument("--limit", type=int, default=500)
    remote.add_argument("--cited", type=int)
    remote.add_argument("--save", action="store_true")
    remote.add_argument("--enrich", action=argparse.BooleanOptionalAction, default=None)
    add = command("add", "Add a DOI or manually enter a paper.")
    add.add_argument("--doi", default="")
    add.add_argument("--title", default="")
    add.add_argument("--authors", default="")
    add.add_argument("--year", type=int)
    add.add_argument("--venue", default="")
    add.add_argument("--arxiv", default="")
    add.add_argument("--url", default="")
    add.add_argument("--pdf-url", default="")
    dois = command("fetch-dois", "Add a text file of DOIs, one per line.")
    dois.add_argument("file", type=Path)
    citations = command("citations", "Refresh citation counts from Semantic Scholar.")
    citations.add_argument("--scope", choices=("library", "catalog"), default="library")
    citations.add_argument("--limit", type=int, metavar="N", default=500)
    citations.add_argument("--force", action="store_true", help="Bypass the Semantic Scholar cache.")
    pdf = command("pdf", "Find or download a paper PDF by its numeric ID.")
    pdf.add_argument("id", type=int)
    sync = command("create-sync", "Create a sync token from the server's command line.")
    sync.add_argument("--copy-library", action="store_true", help="Copy saved papers and annotations from the CLI library.")
    static = command("build-static", "Prepare GitHub Pages files.")
    static.add_argument("directory", type=Path, nargs="?", default=PROJECT / "dist")
    static.add_argument("--include-state", action="store_true")
    return cli


def run(cli, args, store, client):
    if args.command == "setup":
        setup(store, PROJECT / "data", offline=args.offline, proxy=args.proxy,
              download_dblp=args.download_dblp, example_sources=args.example_sources)
    elif args.command == "serve":
        from .server import serve

        origin = args.public_origin
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.path not in ("", "/") or (
                parsed.query or parsed.fragment or parsed.username
            ):
                raise ValueError("Enter a full public origin, without a path.")
            origin = origin.rstrip("/")
        if args.host == "0.0.0.0" and not origin:
            raise ValueError("Use --public-origin with a non-loopback bind address.")
        serve(store, client, args.host, args.port, origin)
    elif args.command == "import-legacy":
        if args.workspace:
            database = args.database or LEGACY_ROOT / "paper_cache.db"
            reports = args.report or [LEGACY_ROOT / "exports" / f"{name}.html" for name in
                                     ("top_100", "top_300", "top_500", "top_1000", "all")]
            state = args.state or LEGACY_ROOT / "paper_state.json"
            pdf_dir = args.pdf_dir or LEGACY_ROOT / "pdf"
        elif args.database:
            database, reports, state, pdf_dir = args.database, args.report, args.state, args.pdf_dir
        else:
            cli.error("import-legacy requires a database path or --workspace")
        result = migrate(store, database, reports, state, pdf_dir, include_cache=not args.skip_catalog)
        print(json_text(result | {"counts": store.overview()["counts"]}))
    elif args.command == "search":
        result = store.list({"q": args.query, "scope": args.scope, "from": args.from_year, "to": args.to_year,
                             "venue": args.venue, "tag": args.tag, "cited": args.cited, "sort": args.sort,
                             "page": args.page, "size": args.size})
        if args.json:
            print(json_text(result))
        else:
            for paper in result["items"]:
                year, count = paper["year"] or "—", paper["citations"]
                citations = "—" if count is None else f"{count:,}"
                print(f"{paper['id']:>6}  {year}  {citations:>8}  {paper['title']}")
            print(f"{result['count']:,} matches · page {result['page']}")
    elif args.command == "discover":
        options = vars(args).copy()
        if args.enrich is None:
            options.pop("enrich")
        result = discover(store, client, options, progress=lambda message: print(message, file=sys.stderr))
        print(json_text(result))
        return 2 if result.get("warning") and result["citations_missing"] else 0
    elif args.command == "add":
        print(json_text(store.paper(add_paper(store, client, vars(args)))))
    elif args.command == "fetch-dois":
        identifiers = {}
        failures = {}
        for row in args.file.read_text(encoding="utf-8").splitlines():
            value = row.split("$%", 1)[0].strip()
            if not value or value.startswith("#"):
                continue
            identifier = doi(value) or doi(value.split(",", 1)[0])
            if not identifier:
                failures[value] = "Invalid DOI."
            else:
                identifiers[identifier] = True
        ids, missing = add_dois(store, client, list(identifiers))
        failures.update(missing)
        print(json_text({"added": ids, "errors": failures}))
        return 2 if failures else 0
    elif args.command == "citations":
        result = refresh_citations(store, client, limit=integer(args.limit, minimum=1, maximum=25_000),
                                   scope=args.scope, force=args.force,
                                   progress=lambda message: print(message, file=sys.stderr))
        print(json_text(result))
        return 2 if result.get("warning") else 0
    elif args.command == "pdf":
        print(cache_pdf(store, client, args.id))
    elif args.command == "create-sync":
        print(store.create_sync(copy_library=args.copy_library))
    elif args.command == "build-static":
        count = build(store, args.directory, include_state=args.include_state)
        print(f"Exported {count:,} papers to {writable_path(args.directory)}")
    return 0


def main():
    cli = parser()
    args = cli.parse_args()
    try:
        if sys.version_info < (3, 10):
            raise ValueError("PaperFinder requires Python 3.10 or later.")
        if args.proxy:
            if "://" not in args.proxy:
                args.proxy = "http://" + args.proxy
            parsed = urlsplit(args.proxy)
            if parsed.scheme != "http" or not parsed.hostname or not parsed.port or (
                parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            ):
                raise ValueError("Use a plain HTTP CONNECT proxy URL with host and port.")
        if args.email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", args.email):
            raise ValueError("Enter a valid contact email.")
        store = Store(args.db)
        if args.command != "setup":
            store.seed_sources()
        snapshot_dir = PROJECT / "data"
        snapshot_path = None if args.dblp_online else args.dblp_xml or default_snapshot(snapshot_dir)
        index_dir = store.path.parent if args.dblp_xml else snapshot_dir
        local_dblp = Snapshot(snapshot_path, index_dir) if snapshot_path else None
        client = Client(store, offline=args.offline, proxy=args.proxy, email=args.email,
                        api_key=os.environ.get("SEMANTIC_SCHOLAR_API_KEY"), local_dblp=local_dblp,
                        s2_delay=args.s2_delay)
        return run(cli, args, store, client)
    except sqlite3.Error as error:
        message = str(error)
        if "no such module: fts5" in message:
            message = "PaperFinder requires a Python SQLite build with FTS5."
        print(f"PaperFinder: {message}", file=sys.stderr)
        return 2
    except (ValueError, LookupError, ProviderError, OSError) as error:
        print(f"PaperFinder: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
