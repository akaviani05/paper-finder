"""Provider adapters. Each adapter stores reusable pages or identifier results."""
import json
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .model import STREAM, arxiv, crossref_record, dblp_record, doi, http_url, normalize_dblp_query
from .store import bounded_text, integer

DAY = 86400
DBLP = "https://dblp.org"
CROSSREF = "https://api.crossref.org"
S2 = "https://api.semanticscholar.org/graph/v1"
UNPAYWALL = "https://api.unpaywall.org"
MAX_RETRY_WAIT = 120
S2_RETRY_DELAYS = (3, 6, 12, 24, 48, 96, 192)
RETRYABLE = {408, 429, 500, 502, 503, 504}


class ProviderError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class SemanticScholarRateLimitError(ProviderError):
    """Every attempt in a Semantic Scholar request hit the rate limit."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def retry_after(value):
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError):
            return 0


class Client:
    def __init__(self, store, *, offline=False, proxy=None, email=None, api_key=None, local_dblp=None,
                 s2_delay=None):
        self.store = store
        self.offline = offline
        self.proxy = proxy
        self.email = email
        self.api_key = api_key
        self.local_dblp = local_dblp
        self.s2_delay = (1.1 if api_key else 3.0) if s2_delay is None else s2_delay
        if not 1 <= self.s2_delay <= MAX_RETRY_WAIT:
            raise ValueError(f"Semantic Scholar request delay must be between 1 and {MAX_RETRY_WAIT} seconds.")
        self.opener = build_opener(NoRedirect(), ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
        self.next_request = {}

    def wait_for_request(self, base):
        if base == S2:
            while wait := self.store.provider_wait(base, time.time(), self.s2_delay):
                if wait > S2_RETRY_DELAYS[-1]:
                    raise ProviderError(f"Semantic Scholar requested a cooldown. Retry in {int(wait) + 1} seconds.", 429)
                time.sleep(wait)
        else:
            wait = self.next_request.get(base, 0) - time.monotonic()
            if wait > MAX_RETRY_WAIT:
                raise ProviderError(f"{urlsplit(base).hostname} requested a cooldown. Retry in {int(wait) + 1} seconds.")
            if wait > 0:
                time.sleep(wait)
            self.next_request[base] = time.monotonic() + 1

    def fetch(self, base, path, params=None, *, payload=None, missing=False):
        if self.offline:
            raise ProviderError("Offline mode is enabled. Use the local catalog or cached PDFs.")
        url = base + path + ("?" + urlencode(params) if params else "")
        headers = {"Accept": "application/json", "User-Agent": "PaperFinder/1.0"}
        if self.email:
            headers["User-Agent"] += f" (mailto:{self.email})"
        if base == S2 and self.api_key:
            headers["x-api-key"] = self.api_key
        if payload is not None:
            headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode() if payload is not None else None
        host = urlsplit(base).hostname
        attempts = len(S2_RETRY_DELAYS) + 1 if base == S2 else 5
        rate_limited_attempts = 0
        for attempt in range(attempts):
            self.wait_for_request(base)
            # ProxyHandler mutates the Request while opening a tunnel.
            request = Request(url, data=body, headers=headers)
            delay = 0
            status = None
            try:
                with self.opener.open(request, timeout=22) as response:
                    data = response.read(24 * 1024 * 1024 + 1)
                    if len(data) > 24 * 1024 * 1024:
                        raise ProviderError(f"{host} returned an unexpectedly large response.")
                    if base == DBLP and b"anubis" in data[:16_384].lower():
                        raise ProviderError("DBLP returned a browser verification page. Use the local catalog "
                                            "or Crossref, or try DBLP from another connection.")
                    return json.loads(data)
            except HTTPError as error:
                status = error.code
                delay = retry_after(error.headers.get("Retry-After"))
                error.close()
                if status == 404 and missing:
                    return None
                if status not in RETRYABLE and (base, status) != (S2, 307):
                    raise ProviderError(f"{host} returned HTTP {status}.", status) from error
                message = f"{host} returned HTTP {status}."
            except (TimeoutError, URLError, OSError):
                message = f"Could not reach {host}."
            except (ValueError, UnicodeError) as error:
                raise ProviderError(f"{host} did not return valid JSON.") from error
            if base == S2:
                rate_limited_attempts += status == 429
                if attempt < len(S2_RETRY_DELAYS):
                    delay = max(delay, S2_RETRY_DELAYS[attempt])
                self.store.defer_provider(base, time.time() + delay)
                max_wait = S2_RETRY_DELAYS[-1]
                if rate_limited_attempts == attempts:
                    raise SemanticScholarRateLimitError(
                        f"Semantic Scholar retries exhausted. HTTP 429 on all {attempts} attempts. "
                        "Completed requests were cached.", 429
                    )
                if attempt == attempts - 1 and delay <= max_wait:
                    raise ProviderError(f"Semantic Scholar retries exhausted. {message} Completed requests were cached.", status)
            else:
                delay = max(delay, 1.5 * 2**attempt + random.uniform(0, 0.6))
                self.next_request[base] = max(self.next_request[base], time.monotonic() + delay)
                max_wait = MAX_RETRY_WAIT
            if attempt == attempts - 1 or delay > max_wait:
                raise ProviderError(f"{message} Completed requests were cached. Retry in {int(delay) + 1} seconds.", status)
        raise AssertionError("request loop exhausted")

    def get_cached(self, key, age, fetch):
        hit = self.store.cache_entries([key]).get(key)
        if hit and (self.offline or (time.time() - hit[1] < age)):
            return hit[0]
        data = fetch()
        self.store.cache({key: data})
        return data

    def dblp(self, query, start, end, limit, *, progress=lambda message: None):
        query = normalize_dblp_query(query)
        if self.local_dblp:
            return self.local_dblp.search(query, start, end, limit, progress)
        stream = STREAM.fullmatch(query)
        # Work by year for a bounded range. This lets large proceedings streams
        # stay within DBLP's result window and makes individual years reusable.
        queries = (f"{query} year:{year}" for year in range(end, start - 1, -1)) if start and end else (query,)
        records = []
        seen = set()
        for term in queries:
            offset = 0
            while len(records) < limit:
                params = {"q": term, "format": "json", "h": 1000, "f": offset, "c": 0}
                key = "dblp:" + urlencode(params)
                data = self.get_cached(key, 14 * DAY, lambda: self.fetch(DBLP, "/search/publ/api", params))
                hits = data["result"]["hits"]
                page = hits.get("hit") or []
                if isinstance(page, dict):
                    page = [page]
                for hit in page:
                    paper = dblp_record(hit["info"])
                    if not paper or paper["dblp_key"] in seen:
                        continue
                    if stream and paper["venue_key"] != stream[1].casefold():
                        continue
                    year = paper["year"]
                    if (start and (year is None or year < start)) or (end and (year is None or year > end)):
                        continue
                    seen.add(paper["dblp_key"])
                    records.append(paper)
                    if len(records) == limit:
                        return records
                offset += len(page)
                if not page or offset >= int(hits.get("@total", len(page))):
                    break
        return records

    def crossref(self, query, start, end, limit, *, venue=False):
        params = {
            "query.container-title" if venue else "query.bibliographic": query,
            "rows": min(limit, 200),
            "select": "DOI,title,author,issued,container-title,is-referenced-by-count,abstract",
        }
        filters = [item for item in (f"from-pub-date:{start}-01-01" if start else None,
                                     f"until-pub-date:{end}-12-31" if end else None) if item]
        if filters:
            params["filter"] = ",".join(filters)
        if self.email:
            params["mailto"] = self.email
        records, cursor, seen = [], "*", set()
        for _ in range((limit + 199) // 200 + 1):
            params["cursor"] = cursor
            cache_key = "crossref:" + urlencode({k: v for k, v in params.items() if k != "mailto"})
            page = self.get_cached(cache_key, 7 * DAY, lambda: self.fetch(CROSSREF, "/works", params))
            message = page["message"]
            items = message.get("items") or []
            for item in items:
                paper = crossref_record(item)
                if paper and paper["doi"] not in seen:
                    seen.add(paper["doi"])
                    records.append(paper)
                    if len(records) == limit:
                        return records
            cursor = message.get("next-cursor")
            if len(items) < params["rows"] or not cursor:
                break
        return records

    def by_doi(self, identifier):
        params = {"mailto": self.email} if self.email else None
        data = self.get_cached("doi:" + identifier, 90 * DAY, lambda: self.fetch(
            CROSSREF, "/works/" + quote(identifier, safe="/"), params, missing=True
        ))
        paper = crossref_record(data["message"]) if data else None
        if not paper:
            raise ProviderError(f"Crossref has no metadata for {identifier}. Add it manually or use its arXiv ID.")
        return paper

    def crossref_ids(self, identifiers):
        results = {}
        present = self.store.cache_entries(["doi:" + identifier for identifier in identifiers])
        missing = []
        for identifier in identifiers:
            entry = present.get("doi:" + identifier)
            if entry and (self.offline or time.time() - entry[1] < (90 if entry[0] else 7) * DAY):
                results[identifier] = entry[0]["message"] if entry[0] else None
            else:
                missing.append(identifier)
        if self.offline:
            return results
        for batch in crossref_batches(missing):
            if len(batch) == 1 and "," in batch[0]:
                identifier = batch[0]
                data = self.fetch(CROSSREF, "/works/" + quote(identifier, safe="/"),
                                  {"mailto": self.email} if self.email else None, missing=True)
                results[identifier] = data["message"] if data else None
                self.store.cache({"doi:" + identifier: data})
                continue
            params = {"filter": ",".join("doi:" + identifier for identifier in batch),
                      "rows": len(batch),
                      "select": "DOI,title,author,issued,container-title,is-referenced-by-count,abstract"}
            if self.email:
                params["mailto"] = self.email
            data = self.fetch(CROSSREF, "/works", params)
            items = {doi(item.get("DOI")): item for item in data["message"].get("items", [])}
            page = {identifier: items.get(identifier) for identifier in batch}
            self.store.cache({"doi:" + identifier: {"message": value} if value else None
                              for identifier, value in page.items()})
            results.update(page)
        return results

    def enrich(self, papers, *, force=False, progress=None, fallback=False):
        lookup = {}
        for paper in papers:
            key = scholar_id(paper)
            if key:
                lookup.setdefault(key, []).append(paper)
        keys = list(lookup)
        cached = self.store.cache_entries(["s2:" + key for key in keys])
        updates = {}
        for key in keys:
            hit = cached.get("s2:" + key)
            if hit and (self.offline or (not force and
                        time.time() - hit[1] < (45 if hit[0] is not None else 7) * DAY)):
                updates[key] = hit[0]
        missing = [key for key in keys if key not in updates]
        failure = None
        rate_limit_exhausted = False
        if not self.offline:
            for start in range(0, len(missing), 500):
                batch = missing[start:start + 500]
                if progress:
                    progress(f"Citations · {start:,} of {len(missing):,} uncached identifiers")
                try:
                    values = self.fetch(S2, "/paper/batch", {"fields": "citationCount,openAccessPdf,externalIds"},
                                        payload={"ids": batch})
                    if not isinstance(values, list) or len(values) != len(batch):
                        raise ProviderError("Semantic Scholar returned a mismatched batch.")
                except ProviderError as error:
                    failure = str(error)
                    rate_limit_exhausted = isinstance(error, SemanticScholarRateLimitError)
                    break
                results = dict(zip(batch, values))
                self.store.cache({"s2:" + key: value for key, value in results.items()})
                updates.update(results)
        for key, targets in lookup.items():
            value = updates.get(key)
            if not isinstance(value, dict):
                continue
            count = value.get("citationCount")
            url = http_url((value.get("openAccessPdf") or {}).get("url"))
            preprint = arxiv((value.get("externalIds") or {}).get("ArXiv"))
            for paper in targets:
                if preprint and not paper.get("arxiv"):
                    paper["arxiv"] = preprint
                if type(count) is int and count >= 0:
                    paper["s2"] = count
                if url and not paper.get("pdf_url"):
                    paper["pdf_url"] = url
        crossref = {}
        if fallback and not rate_limit_exhausted:
            identifiers = list(dict.fromkeys(paper["doi"] for paper in papers
                                              if paper.get("doi") and paper.get("s2") is None
                                              and paper.get("crossref") is None))
            try:
                if identifiers and progress:
                    progress(f"Crossref fallback · {len(identifiers):,} DOIs")
                crossref = self.crossref_ids(identifiers)
            except ProviderError as error:
                failure = f"{failure} Crossref: {error}" if failure else str(error)
                cached_crossref = self.store.cache_entries(["doi:" + identifier for identifier in identifiers])
                crossref = {
                    identifier: entry[0]["message"]
                    for identifier in identifiers
                    if (entry := cached_crossref.get("doi:" + identifier))
                    and entry[0] and time.time() - entry[1] < 90 * DAY
                }
            for paper in papers:
                item = crossref.get(paper.get("doi"))
                count = item.get("is-referenced-by-count") if item else None
                if type(count) is int and count >= 0:
                    paper["crossref"] = count
        return {"identifiers": len(keys), "matched": sum(bool(value) for value in updates.values()),
                "cached": len(keys) - len(missing), "crossref_fallback": sum(bool(v) for v in crossref.values()),
                "warning": failure, "rate_limit_exhausted": rate_limit_exhausted}

    def unpaywall_urls(self, identifier):
        urls = []
        if identifier and self.email:
            try:
                data = self.get_cached("oa:" + identifier, 14 * DAY, lambda: self.fetch(
                    UNPAYWALL, "/v2/" + quote(identifier, safe="/"), {"email": self.email}, missing=True
                )) or {}
                locations = [data.get("best_oa_location")] + (data.get("oa_locations") or [])
                urls.extend(location.get("url_for_pdf") for location in locations if location)
            except ProviderError:
                pass
        return list(dict.fromkeys(url for value in urls if (url := http_url(value))))


def crossref_batches(identifiers):
    batch, size = [], 0
    for identifier in identifiers:
        item_size = len(quote(identifier, safe="")) + 9
        if batch and (len(batch) == 75 or size + item_size > 3500 or "," in identifier):
            yield batch
            batch, size = [], 0
        if "," in identifier:
            yield [identifier]
        else:
            batch.append(identifier)
            size += item_size
    if batch:
        yield batch


def scholar_id(paper):
    if paper.get("doi"):
        return "DOI:" + paper["doi"]
    if paper.get("arxiv"):
        return "ARXIV:" + paper["arxiv"]
    return None


def discovery_options(data, *, local_dblp=False):
    query = bounded_text(data.get("query", ""), 350, "Query")
    provider = data.get("provider", "dblp")
    if provider == "dblp":
        query = normalize_dblp_query(query)
    start = integer(data.get("year_from"), minimum=1, maximum=3000)
    end = integer(data.get("year_to"), minimum=1, maximum=3000)
    if provider not in ("dblp", "crossref") or not query or (start and end and start > end):
        raise ValueError("Enter a query, provider, and valid year range.")
    if provider == "dblp" and start and end and end - start > 100:
        raise ValueError("Use a DBLP year range of 101 years or fewer.")
    return {"query": query, "provider": provider, "year_from": start, "year_to": end,
            "limit": integer(data.get("limit"), 500, 1, 25_000),
            "cited": integer(data.get("cited"), minimum=0),
            "save": data.get("save") is True,
            "enrich": data.get("enrich", provider == "dblp" and not local_dblp) is True}
