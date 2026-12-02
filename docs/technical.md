# PaperFinder technical and hosting guide

## Runtime and setup

Run from the root of the standalone repository. PaperFinder uses Python 3.10+, SQLite with FTS5, and browser-native JavaScript and CSS. curl is used only by the optional DBLP installer.

| Command | Purpose |
| --- | --- |
| `./install.sh` | Initialize the workspace and choose optional example sources and local DBLP data |
| `./install.sh --no-download-dblp --no-example-sources` | Initialize an empty workspace without prompts |
| `./install.sh --download-dblp --example-sources` | Install the DBLP snapshot and example sources without prompts |
| `./install.sh --proxy http://proxy.example.net:3128` | Use a caller-supplied proxy during installation |
| `python -m paperfinder --help` | List CLI commands and global options |

A plain first run creates a database and four example DBLP sources. The installer lets you choose an empty source list for a new workspace. Existing libraries and source definitions are reused. You can add custom sources in the web interface.

## Configuration

| Setting | Purpose |
| --- | --- |
| `--db PATH` or `PAPERFINDER_DB` | Use a distinct SQLite workspace. The default is `data/library.sqlite3`. |
| `--offline` | Disable provider requests. Search the library and DBLP snapshot and open PDFs already available locally. |
| `--dblp-xml PATH` or `PAPERFINDER_DBLP_XML` | Use a specific DBLP XML file or compressed snapshot with its local DTD. |
| `--dblp-online` | Select the public DBLP API instead of the local snapshot. |
| `--proxy URL`, `PAPERFINDER_PROXY`, or `HTTPS_PROXY` | Set an HTTP CONNECT proxy for outbound requests. An explicit flag takes precedence. |
| `--s2-delay SECONDS` or `PAPERFINDER_S2_DELAY` | Set the minimum seconds between Semantic Scholar requests in a workspace. Finite values from 1 to 120 seconds are accepted. |
| `SEMANTIC_SCHOLAR_API_KEY` | Optional API key for Semantic Scholar. PaperFinder supplies it as a request header. |
| `--email ADDRESS` or `PAPERFINDER_EMAIL` | Identify Crossref requests and enable Unpaywall lookups. |
| `PAPERFINDER_SCIHUB_URL` | Set one HTTPS Sci-Hub mirror or a comma-separated list to try in order after the open PDF sources for a paper with a DOI. The defaults are `https://sci-hub.ren` and `https://sci-hub.ru`. Set an empty value to disable this fallback. |

Global flags go before the command. `serve` also accepts `--proxy` and `--s2-delay` after the command name. `setup` also accepts `--proxy` and `--db` after its command name. Keep API keys in the host environment or service manager's secret configuration. Use the same Semantic Scholar delay for the CLI and server when they share a workspace.

## Discovery and citations

The DBLP installer obtains the daily gzip archive and companion schema from the official release services. It checks the archive against the published MD5 before moving it into `data/`. Interrupted transfer bytes can be reused while the advertised checksum stays the same. A dated snapshot is preferable when results must be reproducible. Place a downloaded archive and the DTD named in its `DOCTYPE` together. PaperFinder automatically selects the latest dated snapshot in `data/`, or `dblp.xml.gz` when there is no dated snapshot. [DBLP snapshot guide](https://dblp.org/faq/How%2Bto%2Bparse%2Bdblp%2Bxml.html)

The first local DBLP query streams the XML and builds a reusable SQLite FTS5 index. Allow several gigabytes for the archive and index. Local queries support stream keys such as `conf/stoc` and filters such as `author:"Anna Karlin"`, `title:metric`, `venue:STOC`, and `year:2021`. Crossref handles general queries and venue sources across fields.

~~~sh
python -m paperfinder --offline discover conf/stoc --from 2021 --to 2021 --save
python -m paperfinder discover conf/stoc --from 2021 --to 2021 --enrich
python -m paperfinder citations --scope library --limit 5000
python -m paperfinder search "metric TSP" --venue STOC --from 2021 --to 2021
~~~

Semantic Scholar accepts up to 500 identifiers per request. PaperFinder uses stable DOIs and arXiv IDs, caches successful lookups for 45 days and misses for 7 days, and commits each completed batch before the next request. Snapshot discovery makes citation enrichment opt-in. The default delay is 3 seconds without a key and 1.1 seconds with a key. The server and CLI share a request schedule in SQLite. On HTTP 429 or another temporary failure, the client retries after 3, 6, 12, 24, 48, 96, and 192 seconds, honoring longer `Retry-After` values. If the requested wait exceeds 192 seconds, the stored cooldown applies to subsequent jobs. If all eight attempts return HTTP 429, the job fails and skips Crossref fallback. Public requests share Semantic Scholar's unauthenticated pool. [Semantic Scholar tutorial](https://webflow.semanticscholar.org/product/api/tutorial) · [Graph batch API](https://api.semanticscholar.org/api-docs)

Crossref can supply counts for matching DOIs when Semantic Scholar has no count. The inspector labels the source. PaperFinder displays Semantic Scholar counts first, then legacy counts, then Crossref counts. Different sources can report different counts. A dash means no count is available.

## Hosting

### Shared server

Serve one process per SQLite workspace. The default bind address is `127.0.0.1`, which only accepts connections from the same machine. For a hosted instance, bind to `0.0.0.0`, use an HTTPS reverse proxy that preserves the public Host header, and point it at the PaperFinder port.

~~~sh
python -m paperfinder --db /var/lib/paperfinder/library.sqlite3 serve \
  --host 0.0.0.0 --port 8765 --public-origin https://papers.example.org
~~~

The app shares its catalog, sources, and PDFs across browser and sync libraries. Each library has its own saved papers, reading state, and jobs. Use a network boundary or access controls at your reverse proxy if you want a private deployment. Keep the SQLite database and PDF directory on durable storage. The database holds your annotations and jobs, and new PDFs live in a sibling directory ending in `.pdfs`. Include both in a backup. The DBLP index can be rebuilt from the XML and DTD.

### GitHub Pages

~~~sh
python -m paperfinder --offline build-static dist
python -m http.server 8766 --directory dist
~~~

Export into a new directory and publish its contents with a Pages workflow or a publishing branch. The snapshot uses relative asset paths and browser-local edits. Shared edits, online discovery, and PDF caching run on the Python server. The default export contains library metadata and public links. Pass `--include-state` only when the reading history and notes are intended for publication. [GitHub Pages publishing settings](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site)

## Architecture

| Module | Responsibility |
| --- | --- |
| `paperfinder/store.py` and `schema.sql` | SQLite catalog, annotations, FTS5, durable jobs, cache, and request pacing |
| `paperfinder/dblp_snapshot.py` | Streaming XML parser and atomically published local DBLP index |
| `paperfinder/providers.py` | Public provider adapters, batch enrichment, retries, and response cache |
| `paperfinder/service.py` | Discovery, citation refresh, and other workflows shared by CLI and HTTP handlers |
| `paperfinder/downloads.py` | Public HTTPS PDF resolution, verification, and atomic cache writes |
| `paperfinder/server.py` | Same-origin HTTP API and background job runner |
| `paperfinder/legacy.py` | Read-only migration from the old database, reports, annotations, and PDF directory |
| `web/` | Shared frontend with live-server and static-snapshot data adapters |

The catalog contains discovered records. The library is the set saved for reading. Paper identity uses normalized DOI, DBLP key, or arXiv ID. Distinct editions can retain separate records and notes. Network requests and PDF downloads run outside write transactions, and interrupted server jobs can resume with cached provider responses.

## Legacy data and tests

A fresh installation starts with a new database. For an existing legacy collection use `python -m paperfinder --offline import-legacy PATH`. Pass `--report`, `--state`, and `--pdf-dir` to include reports, reading annotations, and existing PDFs. The `--workspace` shortcut discovers those inputs when this repository sits in the original PaperFinder tree. Legacy PDFs are linked in place.

~~~sh
python -m unittest discover -s tests -v
~~~

The repository excludes workspace databases, SQLite sidecars, downloaded DBLP XML and indexes, PDFs, partial downloads, secrets, and static build output.
