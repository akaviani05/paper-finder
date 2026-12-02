"""Download public HTTPS PDFs and publish them atomically to the local cache."""
import http.client
import ipaddress
import os
import socket
import ssl
import tempfile
import time
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

from .model import http_url
from .providers import ProviderError

MAX_PDF = 64 * 1024 * 1024
CHUNK = 64 * 1024
MAX_LANDING_PAGE = 1024 * 1024
SCIHUB_ORIGINS = "https://sci-hub.ren,https://sci-hub.ru"
# These public hosts can be resolved by the configured HTTP proxy when the
# machine has no external DNS. Other hosts require local validation and pinning.
PROXY_DNS_HOSTS = {
    "arxiv.org", "www.arxiv.org", "export.arxiv.org", "drops.dagstuhl.de",
    "eccc.weizmann.ac.il", "eprint.iacr.org", "www.cs.cmu.edu",
    "proceedings.mlr.press", "papers.nips.cc", "proceedings.neurips.cc",
    "openreview.net", "aclanthology.org", "dl.acm.org", "epubs.siam.org",
    "projecteuclid.org", "link.springer.com", "pmc.ncbi.nlm.nih.gov",
}


def public_endpoint(host, proxy=None):
    if proxy and host in PROXY_DNS_HOSTS:
        return host
    try:
        addresses = [row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    except OSError as error:
        raise ProviderError(f"Could not resolve {host}.") from error
    if not addresses or any(not ipaddress.ip_address(address).is_global or
                            ipaddress.ip_address(address).is_multicast for address in addresses):
        raise ProviderError("PDF host must resolve to a public address.")
    return next((address for address in addresses if ":" not in address), addresses[0])


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, endpoint, proxy):
        super().__init__(host, timeout=16, context=ssl.create_default_context())
        self.endpoint = endpoint
        self.proxy = urlsplit(proxy) if proxy else None

    def connect(self):
        if self.proxy:
            transport = http.client.HTTPConnection(self.proxy.hostname, self.proxy.port or 80, timeout=self.timeout)
            transport.set_tunnel(self.endpoint, 443)
            try:
                transport.connect()
                sock, transport.sock = transport.sock, None
            finally:
                transport.close()
        else:
            sock = socket.create_connection((self.endpoint, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def copy_pdf(response, target, deadline):
    size = int(response.getheader("Content-Length", "0"))
    if size > MAX_PDF:
        raise ProviderError("PDF exceeds the 64 MB cache limit.")
    header = response.read(1024)
    if not header.lstrip().startswith(b"%PDF-"):
        raise ProviderError("The URL returned a page instead of a PDF.")
    total, tail = len(header), header
    target.write(header)
    while chunk := response.read1(CHUNK):
        total += len(chunk)
        if total > MAX_PDF or time.monotonic() > deadline:
            raise ProviderError("PDF exceeded the download size or time limit.")
        target.write(chunk)
        tail = (tail + chunk)[-4096:]
    if (size and total != size) or b"%%EOF" not in tail:
        raise ProviderError("PDF download was incomplete.")


class PDFEmbed(HTMLParser):
    def __init__(self):
        super().__init__()
        self.url = None

    def handle_starttag(self, tag, attrs):
        if self.url or tag not in ("embed", "iframe", "object"):
            return
        attrs = dict(attrs)
        url = attrs.get("data" if tag == "object" else "src")
        if url and (attrs.get("id") == "pdf" or attrs.get("type") == "application/pdf"
                    or urlsplit(url).path.lower().endswith(".pdf")):
            self.url = url


def embedded_pdf(response, deadline):
    page = bytearray()
    while chunk := response.read1(CHUNK):
        page.extend(chunk)
        if len(page) > MAX_LANDING_PAGE or time.monotonic() > deadline:
            raise ProviderError("Sci-Hub's response exceeded the size or time limit.")
    parser = PDFEmbed()
    parser.feed(page.decode("utf-8", errors="replace"))
    parser.close()
    if not parser.url:
        raise ProviderError("Sci-Hub did not return a PDF for this DOI.")
    return parser.url


def fetch_pdf(url, target, proxy, *, scihub=False):
    deadline = time.monotonic() + 90
    for _ in range(6):
        if not http_url(url):
            raise ProviderError("Invalid PDF URL.")
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.port not in (None, 443):
            raise ProviderError("Use a public HTTPS PDF URL.")
        endpoint = public_endpoint(parts.hostname, proxy)
        conn = PinnedHTTPS(parts.hostname, endpoint, proxy)
        try:
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            accept = "application/pdf, text/html" if scihub else "application/pdf"
            conn.request("GET", path, headers={"Accept": accept, "User-Agent": "PaperFinder/1.0"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                    url = urljoin(url, response.getheader("Location"))
                    continue
                if response.status != 200:
                    raise ProviderError(f"The PDF host returned HTTP {response.status}.")
                if scihub and response.getheader("Content-Type", "").partition(";")[0].strip().lower() == "text/html":
                    url = urljoin(url, embedded_pdf(response, deadline))
                    scihub = False
                    continue
                copy_pdf(response, target, deadline)
                return
        finally:
            conn.close()
    raise ProviderError("The PDF URL redirected too many times.")


def cache_pdf(store, client, paper_id):
    existing = store.pdf_path(paper_id)
    if existing:
        return existing
    if client.offline:
        raise ProviderError("This PDF is not cached. Start without --offline to download it.")
    paper = store.paper(paper_id)
    store.pdf_dir.mkdir(parents=True, exist_ok=True)
    target = store.pdf_dir / f"{paper_id}.pdf"
    failures = []
    seen = set()

    def try_urls(urls, *, scihub=False):
        for url in filter(None, urls):
            attempt = (url, scihub)
            if attempt in seen or (not scihub and len(seen) >= 5):
                continue
            seen.add(attempt)
            try:
                with tempfile.NamedTemporaryFile(dir=store.pdf_dir) as temporary:
                    # Publish the verified file atomically on the same filesystem.
                    fetch_pdf(url, temporary, client.proxy, scihub=scihub)
                    temporary.flush()
                    try:
                        os.link(temporary.name, target)
                    except FileExistsError:
                        pass
                store.mark_pdf(paper_id)
                return True
            except (ProviderError, OSError, ValueError, http.client.HTTPException) as error:
                host = urlsplit(url).hostname if http_url(url) else "Invalid URL"
                failures.append(f"{host}: {error}")
        return False

    def known_urls():
        preprint = paper.get("arxiv")
        return (paper.get("pdf_url"), f"https://arxiv.org/pdf/{preprint}" if preprint else None)

    if try_urls(known_urls()):
        return target
    if paper["doi"] or paper["arxiv"]:
        # A fresh identifier lookup can disclose an arXiv copy even when the
        # publisher page is gated.
        paper["pdf_url"] = None
        client.enrich([paper])
        if try_urls(known_urls()) or try_urls(client.unpaywall_urls(paper["doi"])):
            return target
    if paper["doi"]:
        mirrors = os.environ.get("PAPERFINDER_SCIHUB_URL", SCIHUB_ORIGINS).split(",")
        identifier = quote(paper["doi"], safe="/")
        if try_urls((f"{mirror.strip().rstrip('/')}/{identifier}" for mirror in mirrors if mirror.strip()),
                    scihub=True):
            return target
    if failures:
        raise ProviderError("Could not cache the PDF. " + " ".join(dict.fromkeys(failures)))
    raise ProviderError("No accessible PDF URL found. Add a direct HTTPS PDF URL and retry.")
