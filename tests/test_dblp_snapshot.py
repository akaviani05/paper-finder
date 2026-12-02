import gzip
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from paperfinder.dblp_snapshot import Snapshot, default_snapshot
from paperfinder.providers import Client, ProviderError, discovery_options
from paperfinder.server import Worker
from paperfinder.service import discover
from paperfinder.store import Store


SNAPSHOT = """<?xml version="1.0" encoding="ISO-8859-1"?>
<!DOCTYPE dblp SYSTEM "dblp.dtd">
<dblp>
 <proceedings key="conf/stoc/2021"><title>STOC proceedings</title><year>2021</year></proceedings>
 <inproceedings key="conf/stoc/KarlinKG21">
  <author>Anna R. Karlin</author><author>Nathan Klein</author><author>Shayan Oveis Gharan</author>
  <title>A (slightly) improved approximation algorithm for metric TSP.</title>
  <year>2021</year><booktitle>STOC</booktitle>
  <ee>https://doi.org/10.1145/3406325.3451009</ee>
 </inproceedings>
 <inproceedings key="conf/stoc/Other20">
  <author>Mar&iacute;a Sample</author><title>Metric TSP and H&ouml;lder norms in R<sup>2</sup></title>
  <booktitle>STOC</booktitle><year>2020</year>
  <ee>https://arxiv.org/abs/2007.01409</ee>
 </inproceedings>
 <article key="journals/sample/Fox21">
  <author>Fox Sample</author><title>Metric TSP and planar graphs</title>
  <journal>Sample Journal</journal><year>2021</year>
 </article>
</dblp>
"""


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        path = self.root / "dblp-2026-12-01.xml.gz"
        with gzip.open(path, "wt", encoding="iso-8859-1") as file:
            file.write(SNAPSHOT)
        (self.root / "dblp.dtd").write_text('<!ENTITY iacute "&#237;">\n<!ENTITY ouml "&#246;">\n')
        self.snapshot = Snapshot(path, self.root)
        self.store = Store(self.root / "library.sqlite3")
        self.client = Client(self.store, offline=True, local_dblp=self.snapshot)

    def test_stoc_discover_and_save_uses_xml_with_no_network(self):
        self.assertEqual(self.snapshot.path, default_snapshot(self.root))
        with (patch.object(self.client, "fetch", side_effect=AssertionError("Outbound request")),
              patch.object(self.client, "enrich", side_effect=AssertionError("Defaulted to enrichment"))):
            result = discover(self.store, self.client, {
                "provider": "dblp", "query": "conf/stoc", "year_from": 2021,
                "year_to": 2021, "save": True,
            })
        self.assertEqual({"discovered": 1, "matched": 1, "saved": 1}, result)
        [paper] = self.store.list({"q": "metric tsp", "scope": "library"})["items"]
        details = self.store.paper(paper["id"])
        self.assertEqual("conf/stoc/KarlinKG21", details["dblp_key"])
        self.assertEqual("10.1145/3406325.3451009", details["doi"])
        self.assertEqual("Anna R. Karlin, Nathan Klein, Shayan Oveis Gharan", details["authors"])
        self.assertTrue(self.snapshot.ready(self.snapshot.fingerprint()))

    def test_keyword_filters_entities_and_index_reuse(self):
        self.snapshot.ensure(lambda message: None)
        with patch.object(self.snapshot, "build", side_effect=AssertionError("Rebuilt a current index")):
            [paper] = self.client.dblp('author:Maria holder year:2020', None, None, 10)
            self.assertEqual("María Sample", paper["authors"])
            self.assertEqual("Metric TSP and Hölder norms in R2", paper["title"])
            self.assertEqual("https://arxiv.org/pdf/2007.01409", paper["pdf_url"])
            [paper] = self.client.dblp('journal:"Sample Journal" title:metric', 2021, 2021, 10)
            self.assertEqual("journals/sample/Fox21", paper["dblp_key"])
            self.assertEqual(1, len(self.client.dblp('conf:STOC year:2021', None, None, 10)))
            self.assertEqual([], self.client.dblp('conf/stoc', 1990, 1991, 10))

    def test_offline_worker_runs_local_discovery_only(self):
        online_job = self.store.queue("citations", {"scope": "library", "limit": 1, "force": False})
        worker = Worker(self.store, self.client)
        try:
            with self.assertRaises(ProviderError):
                worker.queue("discover", discovery_options({"provider": "crossref", "query": "metric"}))
            local_job = worker.queue("discover", discovery_options({
                "provider": "dblp", "query": "conf/stoc", "year_from": 2021, "year_to": 2021, "enrich": False,
            }))
            for _ in range(80):
                jobs = {job["id"]: job for job in self.store.jobs()}
                if jobs[local_job]["state"] in ("failed", "complete"):
                    break
                time.sleep(0.025)
            self.assertEqual("complete", jobs[local_job]["state"], jobs[local_job]["message"])
            self.assertEqual(1, jobs[local_job]["results"])
            self.assertEqual("queued", jobs[online_job]["state"])
        finally:
            worker.stop.set()
            worker.signal.set()
            worker.thread.join(2)

    def test_external_dtd_path_is_rejected(self):
        untrusted = self.root / "invalid.xml"
        untrusted.write_text('<!DOCTYPE dblp SYSTEM "../dblp.dtd"><dblp></dblp>')
        snapshot = Snapshot(untrusted, self.root)
        with self.assertRaisesRegex(ValueError, "local companion DTD"):
            snapshot.ensure(lambda message: None)
        self.assertFalse(snapshot.index.exists())


if __name__ == "__main__":
    unittest.main()
