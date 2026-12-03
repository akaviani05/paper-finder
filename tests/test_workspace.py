import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from paperfinder.downloads import cache_pdf, fetch_pdf, public_endpoint
from paperfinder.legacy import migrate
from paperfinder.model import dblp_record, doi
from paperfinder.providers import Client, CROSSREF, S2, ProviderError, SemanticScholarRateLimitError, crossref_batches
from paperfinder.server import Handler
from paperfinder.service import add_paper, discover, perform_job
from paperfinder.snapshot import build
from paperfinder.store import Store


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.root = Path(self.home.name)
        self.store = Store(self.root / "library.sqlite")
        self.client = Client(self.store, offline=True)

    def test_exact_identity_full_text_and_reading_state(self):
        paper_id = add_paper(self.store, self.client, {
            "doi": "https://doi.org/10.9999/TeSt", "title": "Café graph matching", "authors": "Zoë Smith",
        })
        self.store.change(paper_id, {"status": "reading", "notes": "Proof outline", "liked": True, "tags": ["Graphs"]})
        [updated] = self.store.add([{"doi": "10.9999/test", "title": "Café graph matching", "year": 2000, "s2": 302}])
        self.assertEqual(paper_id, updated)
        paper = self.store.paper(paper_id)
        self.assertEqual(("reading", "Proof outline", 302), (paper["status"], paper["notes"], paper["citations"]))
        results = self.store.list({"q": 'cafe "zOe" graph', "from": 1996, "cited": 300, "tag": "graphs", "scope": "liked"})
        self.assertEqual([paper_id], [p["id"] for p in results["items"]])
        self.assertEqual(0, self.store.list({"q": "cafe OR definitely-not-a-query"})["count"])
        alternate = add_paper(self.store, self.client, {"doi": "10.9999/other", "title": paper["title"]})
        self.assertNotEqual(alternate, paper_id)
        self.assertEqual("unread", self.store.paper(alternate)["status"])
        add_paper(self.store, self.client, {"doi": "10.9999/tESt"})
        self.assertEqual(2, self.store.overview()["counts"]["library"])

    def test_source_discovery_and_resumable_jobs(self):
        source = self.store.source({"label": "STOC", "provider": "dblp", "query": "conf/stoc", "year_from": "2020"})

        def fetch(base, path, params=None, *, payload=None, **extra):
            self.assertEqual("streamid:conf/stoc:", params["q"])
            hit = {"info": {"key": "conf/stoc/Example", "title": "Example", "year": "2020", "venue": "STOC",
                            "doi": "10.9999/tcs"}}
            return {"result": {"hits": {"hit": hit, "@total": 1}}}

        provider = Client(self.store)
        provider.fetch = fetch
        options = {"query": source["query"], "provider": "dblp", "enrich": False, "source": source["id"], "year_from": 2020}
        job_id = self.store.queue("discover", options)
        self.assertEqual(job_id, self.store.queue("discover", options))
        self.assertEqual(job_id, self.store.claim()[0])
        self.store.recover_jobs()
        job_id, kind, params = self.store.claim()
        self.assertEqual("1 of 1 papers matched.", perform_job(self.store, provider, job_id, kind, params, lambda _: None))
        self.assertEqual(1, self.store.list({"scope": "job", "job": job_id})["count"])
        self.assertEqual(1, self.store.list({"scope": "source", "source": source["id"]})["count"])
        self.assertEqual(0, self.store.list({})["count"])
        self.store.source({"label": "STOC new", "provider": "dblp", "query": "conf/focs"}, source["id"])
        self.assertEqual(0, self.store.list({"scope": "source", "source": source["id"]})["count"])

    def test_semantic_scholar_uses_500_ids_and_caches_nulls(self):
        client = Client(self.store)
        calls = []

        def fetch(base, path, params, *, payload):
            self.assertEqual((S2, "/paper/batch"), (base, path))
            ids = payload["ids"]
            calls.append(len(ids))
            return [None if identifier.endswith("/500") else
                    {"citationCount": 7, "externalIds": {"ArXiv": "2401.00001"}} for identifier in ids]

        client.fetch = fetch
        records = [{"doi": f"10.9999/{i}"} for i in range(1001)]
        stats = client.enrich(records)
        self.assertEqual([500, 500, 1], calls)
        self.assertEqual((1001, 1000), (stats["identifiers"], stats["matched"]))
        self.assertEqual("2401.00001", records[0]["arxiv"])
        self.assertNotIn("s2", records[500])
        cached = self.client.enrich([{"doi": paper["doi"]} for paper in records])
        self.assertEqual(1001, cached["cached"])

    def test_crossref_fallback_keeps_provider_provenance(self):
        client = Client(self.store)

        def fetch(base, path, params=None, **options):
            if base == S2:
                raise ProviderError("Semantic Scholar returned HTTP 429.", 429)
            self.assertEqual((CROSSREF, "/works"), (base, path))
            self.assertEqual("doi:10.9999/a,doi:10.9999/b", params["filter"])
            return {"message": {"items": [{"DOI": "10.9999/B", "is-referenced-by-count": 8},
                                          {"DOI": "10.9999/A", "is-referenced-by-count": 7}]}}

        client.fetch = fetch
        records = [{"title": "A", "doi": "10.9999/a"}, {"title": "B", "doi": "10.9999/b"}]
        stats = client.enrich(records, fallback=True)
        self.assertIn("429", stats["warning"])
        self.assertEqual(2, stats["crossref_fallback"])
        ids = self.store.add(records, saved=True)
        self.assertEqual((7, "Crossref"), tuple(self.store.paper(ids[0])[k] for k in ("citations", "citation_source")))
        self.assertEqual([["10.9999/a"], ["10.9999/b,c"], ["10.9999/d"]],
                         list(crossref_batches(["10.9999/a", "10.9999/b,c", "10.9999/d"])))

        options = {"query": "conf/stoc", "enrich": True}
        with patch.object(client, "dblp", side_effect=lambda *args, **kwargs: [
            {"title": "A", "doi": "10.9999/a"}, {"title": "B", "doi": "10.9999/b"},
        ]):
            result = discover(self.store, client, options)
            self.assertEqual((2, 0, 0), tuple(result[key] for key in (
                "matched", "semantic_scholar_matched", "citations_missing",
            )))
            job_id = self.store.queue("discover", options)
            message = perform_job(self.store, client, job_id, "discover", options, lambda _: None)
            self.assertIn("2 of 2 papers matched.", message)
            self.assertIn("429", message)

    def test_discovery_skips_crossref_after_semantic_scholar_rate_limits_every_attempt(self):
        client = Client(self.store)
        options = {"query": "conf/stoc", "enrich": True}
        records = [{"title": "A", "doi": "10.9999/a", "crossref": 7}]
        job_id = self.store.queue("discover", options)
        error = SemanticScholarRateLimitError("Semantic Scholar retries exhausted. HTTP 429 on all 8 attempts.", 429)
        with (patch.object(client, "dblp", return_value=records),
              patch.object(client, "fetch", side_effect=error),
              patch.object(client, "crossref_ids") as crossref):
            with self.assertRaisesRegex(ProviderError, "HTTP 429 on all 8 attempts"):
                perform_job(self.store, client, job_id, "discover", options, lambda _: None)
            crossref.assert_not_called()

    def test_migration_reads_legacy_and_preserves_later_changes(self):
        legacy = self.root / "legacy.sqlite"
        with sqlite3.connect(legacy) as conn:
            conn.execute("CREATE TABLE found_papers(doi,title,authors,year,citations,link,conference,found_date)")
            conn.execute("INSERT INTO found_papers VALUES (?,?,?,?,?,?,?,?)", (
                "10.9999/test", "Graph theory", "X. Li", 1999, 20, "", "STOC 1999", "2005-01-01",
            ))
            conn.execute("CREATE TABLE dblp_cache(query,results)")
            hit = {"info": {"key": "conf/focs/Doe", "title": "Other work", "year": ["1998", "1999"], "venue": "FOCS"}}
            conn.execute("INSERT INTO dblp_cache VALUES (?,?)", ("FOCS", json.dumps({
                "result": {"hits": {"hit": [hit]}}})))
        before = hashlib.sha256(legacy.read_bytes()).digest()
        pdfs = self.root / "legacy-pdf"
        pdfs.mkdir()
        pdf = pdfs / "1999-Li-Graph-theory.pdf"
        pdf.write_bytes(b"%PDF-1.6\n%%EOF")
        notes = self.root / "state.json"
        notes.write_text(json.dumps({"readPapers": ["10.9999/TEST"], "paperNotes": {"10.9999/test": "Old note"}}))
        migrated = migrate(self.store, legacy, state_file=notes, pdf_dir=pdfs)
        self.assertEqual((1, 1, 1), tuple(migrated[k] for k in ("database", "cached_hits", "annotations")))
        paper_id = self.store.list({})["items"][0]["id"]
        self.assertEqual(pdf, cache_pdf(self.store, self.client, paper_id))
        self.assertEqual("Old note", self.store.paper(paper_id)["notes"])
        self.store.change(paper_id, {"status": "unread", "notes": ""})
        migrate(self.store, legacy, state_file=notes, pdf_dir=pdfs)
        self.assertEqual("unread", self.store.paper(paper_id)["status"])
        self.assertEqual("", self.store.paper(paper_id)["notes"])
        self.assertEqual(before, hashlib.sha256(legacy.read_bytes()).digest())
        self.assertEqual(2, self.store.list({"scope": "catalog"})["count"])

    def test_dblp_activity_counts_papers_with_actual_citation_results(self):
        client = Client(self.store)
        options = {"provider": "dblp", "query": "conf/stoc", "enrich": True, "cited": 1}
        records = [
            {"title": "First", "doi": "10.9999/a", "dblp_key": "conf/stoc/A1"},
            {"title": "First", "doi": "10.9999/a", "dblp_key": "conf/stoc/A2"},
            {"title": "Second", "doi": "10.9999/b", "dblp_key": "conf/stoc/B"},
            {"title": "Third", "doi": "10.9999/c", "dblp_key": "conf/stoc/C"},
        ]

        def fetch(base, path, params=None, *, payload=None, **extra):
            self.assertEqual(S2, base)
            self.assertEqual(["DOI:10.9999/a", "DOI:10.9999/b", "DOI:10.9999/c"], payload["ids"])
            return [{"citationCount": 0}, {"paperId": "metadata-only"}, None]

        def crossref_lookup(identifiers):
            self.assertEqual(["10.9999/b", "10.9999/c"], identifiers)
            self.store.cache({"doi:10.9999/b": {"message": {"is-referenced-by-count": 8}}})
            raise ProviderError("Crossref returned HTTP 503.")

        job_id = self.store.queue("discover", options)
        with (patch.object(client, "dblp", return_value=records), patch.object(client, "fetch", side_effect=fetch),
              patch.object(client, "crossref_ids", side_effect=crossref_lookup)):
            with self.assertRaisesRegex(ProviderError, "1 of 3 papers matched"):
                perform_job(self.store, client, job_id, "discover", options, lambda _: None)
        self.store.job_state(job_id, "failed", "A provider stopped before finishing.")
        [job] = self.store.jobs()
        self.assertEqual((1, 1, 1), tuple(job[key] for key in (
            "citation_semantic_scholar", "citation_crossref", "citation_failed",
        )))
        self.assertEqual(1, job["results"])

    def test_pdf_prefers_known_arxiv_and_is_cached(self):
        paper_id = add_paper(self.store, self.client, {"title": "A public paper", "arxiv": "2401.00001v2"})
        client = Client(self.store)
        def download(url, target, proxy, *, scihub):
            self.assertFalse(scihub)
            target.write(b"%PDF-1.6\n%%EOF")

        with patch("paperfinder.downloads.fetch_pdf", side_effect=download) as fetch:
            result = cache_pdf(self.store, client, paper_id)
        self.assertEqual("https://arxiv.org/pdf/2401.00001", fetch.call_args.args[0])
        self.assertEqual(b"%PDF-1.6\n%%EOF", result.read_bytes())
        self.assertEqual(result, cache_pdf(self.store, self.client, paper_id))
        with self.assertRaises(ProviderError):
            public_endpoint("127.0.0.1")

    def test_scihub_runs_after_open_pdf_candidates(self):
        [paper_id] = self.store.add([{"title": "Fallback paper", "doi": "10.9999/test#v2",
                                     "pdf_url": "https://publisher.example/missing.pdf"}])
        client = Client(self.store)
        open_urls = [f"https://repository.example/{i}.pdf" for i in range(4)]
        attempts = []

        def download(url, target, proxy, *, scihub):
            attempts.append(url)
            if not scihub:
                raise ProviderError("PDF unavailable.")
            if url.startswith("https://offline.example/"):
                raise ProviderError("Could not resolve offline.example.")
            target.write(b"%PDF-1.6\n%%EOF")

        with (patch.dict("os.environ", {"PAPERFINDER_SCIHUB_URL": "https://offline.example, https://mirror.example/"}),
              patch.object(client, "enrich"), patch.object(client, "unpaywall_urls", return_value=open_urls),
              patch("paperfinder.downloads.fetch_pdf", side_effect=download)):
            result = cache_pdf(self.store, client, paper_id)
        self.assertEqual(["https://publisher.example/missing.pdf", *open_urls,
                          "https://offline.example/10.9999/test%23v2",
                          "https://mirror.example/10.9999/test%23v2"], attempts)
        self.assertEqual(b"%PDF-1.6\n%%EOF", result.read_bytes())

    def test_scihub_resolves_embedded_pdf_through_checked_https(self):
        class Response(io.BytesIO):
            status = 200

            def __init__(self, content, content_type):
                super().__init__(content)
                self.content_type = content_type

            def getheader(self, name, default=None):
                return self.content_type if name == "Content-Type" else default

        with (patch("paperfinder.downloads.public_endpoint") as endpoint,
              patch("paperfinder.downloads.PinnedHTTPS") as connection):
            connection.return_value.getresponse.side_effect = [
                Response(b'<embed id="pdf" src="//files.example/paper.pdf#page=1">', "text/html; charset=utf-8"),
                Response(b"%PDF-1.6\n%%EOF", "application/pdf"),
            ]
            result = io.BytesIO()
            fetch_pdf("https://mirror.example/10.9999/test", result, None, scihub=True)
        self.assertEqual(["mirror.example", "files.example"], [call.args[0] for call in endpoint.call_args_list])
        self.assertEqual(b"%PDF-1.6\n%%EOF", result.getvalue())

    def test_full_text_paging_clamps_to_last_filtered_page(self):
        ids = self.store.add([{"title": title, "local_key": title} for title in
                              ("Graph C", "Graph A", "Graph B", "Graph D", "Unrelated")], saved=True)
        self.store.change(ids[3], {"saved": False})
        result = self.store.list({"q": "gra", "sort": "title", "size": 2, "page": 99})
        self.assertEqual((3, 2), (result["count"], result["page"]))
        self.assertEqual([ids[0]], [paper["id"] for paper in result["items"]])
        empty = self.store.list({"q": "missing", "page": 10})
        self.assertEqual((0, 1, []), (empty["count"], empty["page"], empty["items"]))

    def test_token_libraries_isolate_and_persist_reading_data(self):
        paper_id = add_paper(self.store, self.client, {"title": "Graph theory"})
        self.store.change(paper_id, {"notes": "Shared note", "tags": ["Shared"], "liked": True})
        token = self.store.create_sync(copy_library=True)
        first_id = self.store.workspace_for_token(token)
        first = self.store.for_workspace(first_id)
        second = self.store.for_workspace(self.store.workspace_for_token(self.store.create_sync()))
        self.assertIsNone(self.store.workspace_for_token("pf_" + "0" * 43))
        with self.store.connection() as conn:
            self.assertEqual(hashlib.sha256(token.encode()).hexdigest(), conn.execute(
                "SELECT token_hash FROM sync_workspaces WHERE id=?", (first_id,)).fetchone()[0])

        self.assertEqual("Shared note", first.paper(paper_id)["notes"])
        self.assertEqual("", second.paper(paper_id)["notes"])
        self.assertEqual([], second.paper(paper_id)["tags"])
        self.assertEqual(0, second.overview()["counts"]["library"])
        first.change(paper_id, {"status": "reading", "notes": "Token note", "tags": ["Private"]})
        self.assertEqual(["Private"], first.overview()["tags"])
        self.assertEqual(["Shared"], self.store.overview()["tags"])
        self.assertEqual([paper_id], [p["id"] for p in first.list({
            "q": "graph", "scope": "liked", "tag": "private", "sort": "added",
        })["items"]])
        self.assertEqual(0, second.list({"q": "graph", "scope": "liked"})["count"])
        self.assertEqual(1, second.list({"scope": "catalog", "status": "unread"})["count"])

        reopened = Store(self.store.path)
        synced = reopened.for_workspace(reopened.workspace_for_token(token))
        paper = synced.paper(paper_id)
        self.assertEqual(("Token note", "reading", 1), (paper["notes"], paper["status"], paper["liked"]))
        synced.change(paper_id, {"saved": False, "liked": False, "notes": "", "tags": []})
        self.assertEqual(0, first.overview()["counts"]["library"])
        self.assertEqual([], first.paper(paper_id)["tags"])
        self.assertEqual("Shared note", self.store.paper(paper_id)["notes"])

    def test_browser_workspaces_start_clean_and_sync_their_own_state(self):
        paper_id = add_paper(self.store, self.client, {"title": "Graph theory"})
        self.store.change(paper_id, {"notes": "Legacy note", "tags": ["Legacy"], "liked": True})

        def request(method, path, *, token=None, data=None, options=None):
            handler = object.__new__(Handler)
            handler.server = SimpleNamespace(store=self.store, client=self.client, worker=None)
            handler.command = method
            handler.headers = {"Authorization": f"Bearer {token}"} if token else {}
            handler.data = lambda: data
            handler.json = lambda payload, code=200: (code, payload)
            handler.error = lambda code, message: (code, message)
            return handler.route(path, options or {})

        first = request("POST", "/api/browser")[1]["token"]
        path = f"/api/papers/{paper_id}"
        patch = {"notes": "Browser note", "tags": ["Browser"], "liked": True}
        self.assertEqual(200, request("PATCH", path, token=first, data=patch)[0])

        second = request("POST", "/api/browser")[1]["token"]
        overview = request("GET", "/api/overview", token=second)[1]
        self.assertEqual((1, 0, []), (overview["counts"]["library"], overview["counts"]["liked"], overview["tags"]))
        paper = request("GET", path, token=second)[1]
        self.assertEqual((0, "", []), (paper["liked"], paper["notes"], paper["tags"]))
        liked = request("GET", "/api/papers", token=second, options={"scope": "liked"})[1]
        self.assertEqual([], liked["items"])

        self.assertEqual("Browser note", request("GET", path, token=first)[1]["notes"])
        self.assertEqual(401, request("GET", path)[0])
        self.assertEqual(401, request("POST", "/api/sync", data={"copy_library": True})[0])
        synced = request("POST", "/api/sync", token=first, data={"copy_library": True})[1]["token"]
        paper = request("GET", path, token=synced)[1]
        self.assertEqual((1, "Browser note", ["Browser"]),
                         (paper["liked"], paper["notes"], [tag["name"] for tag in paper["tags"]]))
        self.assertEqual("Legacy note", self.store.paper(paper_id)["notes"])

    def test_token_adds_and_discovery_saves_stay_in_the_token_library(self):
        user = self.store.for_workspace(self.store.workspace_for_token(self.store.create_sync()))
        query = {"q": "man ent", "sort": "title", "size": 1, "page": 99}
        self.assertEqual({"items": [], "count": 0, "size": 1, "page": 1}, user.list(query))
        manual_id = add_paper(user, self.client, {"title": "Manual entry"})
        results = user.list(query)
        self.assertEqual((1, 1, [manual_id]),
                         (results["count"], results["page"], [p["id"] for p in results["items"]]))
        self.assertEqual(0, self.store.list(query)["count"])
        self.assertEqual(1, self.store.list({**query, "scope": "catalog"})["count"])
        [found_id] = self.store.add([{"title": "A discovery", "doi": "10.9999/found"}])
        params = {"provider": "dblp"}
        job = user.queue("discover", params)
        self.assertNotEqual(job, self.store.queue("discover", params))
        self.assertEqual((job, "discover", params, user.workspace), self.store.claim(include_workspace=True))
        user.finish_discovery([found_id], job, save=True)
        self.assertEqual({manual_id, found_id}, {p["id"] for p in user.list({})["items"]})
        self.assertEqual(0, self.store.list({})["count"])
        self.assertEqual([job], [item["id"] for item in user.jobs()])
        self.assertEqual(0, self.store.list({"scope": "job", "job": job})["count"])
        self.assertEqual(1, user.list({"scope": "job", "job": job})["count"])
        self.assertEqual([found_id], [p["id"] for p in user.list({"q": "disc"})["items"]])
        self.store.add([{"title": "An updated title", "doi": "10.9999/found"}])
        self.assertEqual(0, user.list({"q": "disc"})["count"])
        self.assertEqual([found_id], [p["id"] for p in user.list({"q": "updated tit"})["items"]])

    def test_portable_snapshot_omits_private_state_by_default(self):
        paper_id = add_paper(self.store, self.client, {"title": "Graph theory"})
        self.store.change(paper_id, {"notes": "Private notes", "liked": True})
        default = self.root / "site"
        self.assertEqual(1, build(self.store, default))
        self.assertTrue((default / ".nojekyll").is_file())
        item = json.loads((default / "library.json").read_text())["papers"][0]
        self.assertEqual(("", 0, False), (item["notes"], item["liked"], item["cached_pdf"]))
        annotated = self.root / "annotated"
        build(self.store, annotated, include_state=True)
        self.assertIn("Private notes", (annotated / "library.json").read_text())
        self.assertNotIn("Private notes", (default / "library.json").read_text())

    def test_identifier_and_provider_normalization(self):
        self.assertEqual("10.9999/a+b", doi("http://dx.doi.org/10.9999/A%2BB"))
        self.assertIsNone(doi("https://example.net/10.9999/a"))
        item = dblp_record({"key": "conf/stoc/Example", "title": "A &amp; B",
                            "ee": ["https://arxiv.org/abs/2302.00001"], "year": ["2002", "2003"],
                            "authors": {"author": {"text": "J. Example 0001"}}})
        self.assertEqual(("A & B", 2002, "J. Example 0001", "2302.00001"),
                         (item["title"], item["year"], item["authors"], item["arxiv"]))


if __name__ == "__main__":
    unittest.main()
