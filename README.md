# PaperFinder

PaperFinder is a self-hosted research library. Find papers across fields, organize a reading queue, keep notes and tags, and cache public PDFs. The web app and CLI share a local SQLite database.

## Setup

Requires Python 3.10+ with SQLite FTS5. Install curl if you want to download the optional DBLP snapshot. Python and the browser handle the rest.

~~~sh
./install.sh
python -m paperfinder serve
~~~

Open http://127.0.0.1:8765 on the server, or use its network address from another device. Setup asks whether to add example computer science sources and download the DBLP snapshot. For a fresh library in another field, skip both and add your own sources in the app. You can also run the installer as `python -m paperfinder setup`.

To host on a public IP address, bind to all interfaces and set the public origin to the address and port people will open:

~~~sh
python -m paperfinder serve --host 0.0.0.0 --port 8765 \
  --public-origin http://papers.example.org:8765
~~~

Replace the example URL with the public URL people will open, and allow port 8765 through the server firewall. If you use a domain or reverse proxy, set `--public-origin` to that exact URL.

## Usage

- **Discover** searches DBLP for computer science and Crossref across fields. Save matching papers, or add a paper by DOI or manually.
- **Sources** keeps your conference and journal searches. Use a DBLP stream such as `conf/stoc` or a Crossref venue name.
- **All papers** holds reading status, notes, tags, likes, and cached PDFs. Run `python -m paperfinder --offline serve` to use the local library and downloaded snapshot.
- **Citations** in Discover enriches records from Semantic Scholar and Crossref. If you have a Semantic Scholar key, set `SEMANTIC_SCHOLAR_API_KEY` in the server environment.

~~~sh
python -m paperfinder --offline search "graph matching"
python -m paperfinder --offline discover conf/stoc --from 2021 --to 2021 --save
python -m paperfinder discover "river biodiversity" --provider crossref --limit 50 --save
python -m paperfinder serve --proxy http://proxy.example.net:3128
~~~

Use your own proxy URL when needed. The STOC example uses the local DBLP snapshot.

## Sync across devices

Open **Sync → Create a token** to start a token library. Leave **Copy this browser’s library** checked to bring over saved papers, reading status, notes, likes, and tags, or clear it to start with an empty library. Save the token and select **Start syncing**.

On another device, open the same PaperFinder server and choose **Sync → Sign in** with that token. Changes save to SQLite as you work. Select **Synced → Sync now** to refresh an open tab. Anyone with the token can open and edit its library. Use HTTPS when accessing the server remotely.

Each browser profile starts with the server library’s saved papers and a clean reading state. Its edits are associated with that browser profile until you choose to sync. Signing out restores the browser’s own library. The catalog, source definitions, PDF links, and cached PDFs are shared. Static snapshots store edits in the current browser.

Annotations from the previous shared library remain in the CLI library. To recover them, run `python -m paperfinder create-sync --copy-library` on the server, using the same `--db` option or `PAPERFINDER_DB` setting as the running server, then sign in with the printed token.

See the [technical and hosting guide](docs/technical.md) for deployment, configuration, downloads, citation pacing, and migration.
