import gzip
import hashlib
import io
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from paperfinder.__main__ import parser
from paperfinder.providers import Client, ProviderError, S2, SemanticScholarRateLimitError
from paperfinder.setup import download_snapshot, setup
from paperfinder.store import Store


class SetupAndRateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "library.sqlite3")

    def test_setup_can_start_without_data_or_example_sources(self):
        with patch("paperfinder.setup.curl", side_effect=AssertionError("Unexpected network request")):
            setup(self.store, self.root / "data", download_dblp=False, example_sources=False)
        self.store.seed_sources()
        self.assertEqual([], self.store.overview()["sources"])

    def test_installer_verifies_archive_and_installs_companion_schema(self):
        archive = gzip.compress(b'<!DOCTYPE dblp SYSTEM "dblp.dtd">\n<dblp/>')
        checksum = hashlib.md5(archive).hexdigest()

        def fake_curl(url, proxy, *options, capture=False):
            self.assertEqual("http://proxy.example.net:3128", proxy)
            if capture:
                return (checksum + "  dblp.xml.gz\n").encode()
            target = Path(options[options.index("--output") + 1])
            target.write_bytes(b"<!ELEMENT dblp ANY>" if url.endswith("/dblp.dtd") else archive)

        data = self.root / "data"
        with patch("paperfinder.setup.curl", side_effect=fake_curl) as fetch:
            setup(self.store, data, proxy="http://proxy.example.net:3128",
                  download_dblp=True, example_sources=True)
            setup(self.store, data, download_dblp=True, example_sources=True)
        self.assertEqual(3, fetch.call_count)
        self.assertEqual(archive, (data / "dblp.xml.gz").read_bytes())
        self.assertTrue((data / "dblp.dtd").is_file())
        self.assertFalse(list(data.glob("*.part*")))
        self.assertEqual(4, len(self.store.overview()["sources"]))

    def test_installer_rejects_bad_checksum(self):
        def fake_curl(url, proxy, *options, capture=False):
            if capture:
                return b"00000000000000000000000000000000  dblp.xml.gz"
            target = Path(options[options.index("--output") + 1])
            target.write_bytes(b"Invalid archive")

        with patch("paperfinder.setup.curl", side_effect=fake_curl):
            with self.assertRaisesRegex(ValueError, "checksum"):
                download_snapshot(self.root)
        self.assertFalse((self.root / "dblp.xml.gz").exists())

    def test_server_accepts_explicit_proxy_and_pacing(self):
        values = parser().parse_args(["serve", "--proxy", "http://proxy.example.net:3128", "--s2-delay", "5"])
        self.assertEqual("http://proxy.example.net:3128", values.proxy)
        self.assertEqual(5, values.s2_delay)

    def test_semantic_scholar_observes_retry_after_and_shared_delay(self):
        now = [100.0]
        seen = []
        requests = []
        response_headers = Message()
        response_headers["Retry-After"] = "7"
        first = Client(self.store, api_key="fixture-key", s2_delay=3)
        second = Client(Store(self.store.path), api_key="fixture-key", s2_delay=3)

        def respond(request, timeout):
            seen.append(now[0])
            requests.append(request)
            self.assertEqual("fixture-key", request.get_header("X-api-key"))
            if len(seen) == 1:
                raise HTTPError(request.full_url, 429, "Rate limited", response_headers, io.BytesIO())
            return io.BytesIO(b"[]")

        def advance(seconds):
            now[0] += seconds

        with (patch("paperfinder.providers.time.time", side_effect=lambda: now[0]),
              patch("paperfinder.providers.time.sleep", side_effect=advance),
              patch.object(first.opener, "open", side_effect=respond),
              patch.object(second.opener, "open", side_effect=respond)):
            self.assertEqual([], first.fetch(S2, "/paper/batch", payload={"ids": ["DOI:10.9999/example"]}))
            self.assertEqual([], second.fetch(S2, "/paper/batch", payload={"ids": ["ARXIV:2501.00001"]}))
        self.assertEqual([100.0, 107.0, 110.0], seen)
        self.assertIsNot(requests[0], requests[1])

    def test_semantic_scholar_retries_through_192_seconds_and_resets_after_success(self):
        now = [100.0]
        seen = []
        client = Client(self.store)

        def respond(request, timeout):
            seen.append(now[0])
            if len(seen) == 8:
                return io.BytesIO(b"[]")
            raise HTTPError(request.full_url, 429, "Rate limited", Message(), io.BytesIO())

        def advance(seconds):
            now[0] += seconds

        with (patch("paperfinder.providers.time.time", side_effect=lambda: now[0]),
              patch("paperfinder.providers.time.sleep", side_effect=advance),
              patch.object(client.opener, "open", side_effect=respond)):
            self.assertEqual([], client.fetch(S2, "/paper/batch"))
            with self.assertRaisesRegex(SemanticScholarRateLimitError, "HTTP 429 on all 8 attempts"):
                client.fetch(S2, "/paper/batch")
        expected = [3, 6, 12, 24, 48, 96, 192]
        self.assertEqual(expected + [3] + expected, [second - first for first, second in zip(seen, seen[1:])])

    def test_long_cooldown_does_not_send_another_request(self):
        headers = Message()
        headers["Retry-After"] = "240"
        client = Client(self.store)
        error = HTTPError(S2, 429, "Rate limited", headers, io.BytesIO())
        with (patch("paperfinder.providers.time.time", return_value=100.0),
              patch.object(client.opener, "open", side_effect=error) as send):
            with self.assertRaisesRegex(ProviderError, "HTTP 429"):
                client.fetch(S2, "/paper/batch")
            with self.assertRaisesRegex(ProviderError, "cooldown"):
                client.fetch(S2, "/paper/batch")
        self.assertEqual(1, send.call_count)


if __name__ == "__main__":
    unittest.main()
