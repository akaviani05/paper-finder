"""Publication identity and metadata normalization."""
import re
import unicodedata
from html import unescape
from urllib.parse import quote, unquote, urlsplit

DOI = re.compile(r"10\.\d{4,9}/\S+", re.I)
STREAM = re.compile(r"(?:stream(?:id)?:)?((?:conf|journals)/[\w.-]+):?/?", re.I)
ARXIV = re.compile(r"(?:\d{4}\.\d{4,5}|[a-z.\-]+/\d{7})(?:v\d+)?", re.I)


def integer(value, default=None, minimum=0, maximum=2**31 - 1):
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        raise ValueError("Expected a whole number.")
    try:
        result = int(value)
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError("Expected a whole number.") from error
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("Expected a whole number.")
    if not minimum <= result <= maximum:
        raise ValueError(f"Expected a number from {minimum} to {maximum}.")
    return result


def doi(value):
    value = str(value or "").strip()
    if "://" in value:
        try:
            url = urlsplit(value)
            if url.hostname not in ("doi.org", "dx.doi.org"):
                return None
            value = unquote(url.path.lstrip("/"))
        except ValueError:
            return None
    value = re.sub(r"^doi:\s*", "", value, flags=re.I)
    return value.lower() if len(value) <= 500 and DOI.fullmatch(value) else None


def doi_url(value):
    return "https://doi.org/" + quote(value, safe="/")


def arxiv(value):
    value = str(value or "").strip()
    if "://" in value:
        try:
            url = urlsplit(value)
            if url.hostname not in ("arxiv.org", "www.arxiv.org", "export.arxiv.org"):
                return None
            value = re.sub(r"^/(?:abs|pdf)/", "", url.path).removesuffix(".pdf")
        except ValueError:
            return None
    value = re.sub(r"^arxiv:\s*", "", value, flags=re.I)
    return re.sub(r"v\d+$", "", value.lower()) if ARXIV.fullmatch(value) else None


def arxiv_from_doi(identifier):
    return arxiv(identifier.removeprefix("10.48550/arxiv.")) if identifier and identifier.startswith("10.48550/arxiv.") else None


def http_url(value):
    if not isinstance(value, str) or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in ("https", "http") and url.hostname and not url.username and not url.password:
            return value
    except ValueError:
        pass
    return None


def clean(value):
    return " ".join(unescape(re.sub(r"</?[A-Za-z][\w:.-]*(?:\s+[^<>]*?)?\s*/?>", " ", str(value or ""))).split())


def search_terms(value):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value), re.UNICODE)


def normalize_dblp_query(query):
    match = STREAM.fullmatch(query)
    return f"streamid:{match[1].casefold()}:" if match else query


def venue_info(venue, year, key=None):
    venue = clean(venue)
    if year and venue.endswith(f" {year}"):
        venue = venue[:-(len(str(year)) + 1)]
    if not key:
        name = re.sub(r"\s*\(\d+\)$", "", venue).casefold()
        for alias, stream in (
            (("stoc", "symposium on theory of computing", "acm symposium on theory of computing"), "conf/stoc"),
            (("focs", "swat", "sfcs", "foundations of computer science"), "conf/focs"),
            (("soda", "symposium on discrete algorithms", "acm-siam symposium on discrete algorithms"), "conf/soda"),
            (("icalp", "international colloquium on automata, languages and programming"), "conf/icalp"),
        ):
            if name in alias:
                key = stream
                break
    return venue, key


def dblp_record(info):
    title = clean(info.get("title"))
    key = info.get("key")
    if not title or not key or info.get("type") == "Editorship":
        return None
    nodes = (info.get("authors") or {}).get("author", [])
    if not isinstance(nodes, list):
        nodes = [nodes]
    names = [clean(n.get("text") if isinstance(n, dict) else n) for n in nodes]
    editions = info.get("ee") or []
    if not isinstance(editions, list):
        editions = [editions]
    identifier = doi(info.get("doi")) or next(filter(None, map(doi, editions)), None)
    preprint = arxiv_from_doi(identifier) or next(filter(None, map(arxiv, editions)), None)
    years = info.get("year")
    years = years if isinstance(years, list) else [years]
    year = next((int(value) for value in years if re.fullmatch(r"[1-3]\d{3}", str(value))), None)
    parts = key.split("/")
    stream = "/".join(parts[:2]) if parts[0] in ("conf", "journals") else None
    venue = info.get("venue")
    if isinstance(venue, list):
        venue = " / ".join(map(str, venue))
    venue, stream = venue_info(venue, year, stream)
    return {
        "title": title, "authors": ", ".join(filter(None, names)), "year": year,
        "doi": identifier, "dblp_key": key, "arxiv": preprint,
        "url": doi_url(identifier) if identifier else http_url(info.get("url")),
        "pdf_url": f"https://arxiv.org/pdf/{preprint}" if preprint else
            next((v for v in editions if http_url(v) and urlsplit(v).path.lower().endswith(".pdf")), None),
        "venue": venue, "venue_key": stream,
    }


def crossref_record(data):
    title = data.get("title") or []
    title = clean(title if isinstance(title, str) else next(iter(title), ""))
    identifier = doi(data.get("DOI"))
    if not title or not identifier:
        return None
    issued = (data.get("issued") or {}).get("date-parts") or [[]]
    year = integer(issued[0][0], minimum=1, maximum=3000) if issued[0] else None
    venue = data.get("container-title") or []
    venue, key = venue_info(next(iter(venue), "") if isinstance(venue, list) else venue, year)
    authors = [clean(a.get("name") or " ".join(filter(None, (a.get("given"), a.get("family")))))
               for a in data.get("author") or []]
    return {
        "doi": identifier, "arxiv": arxiv_from_doi(identifier), "title": title, "year": year, "authors": ", ".join(filter(None, authors)),
        "venue": venue, "venue_key": key, "url": doi_url(identifier),
        "crossref": integer(data.get("is-referenced-by-count")), "abstract": clean(data.get("abstract")),
    }
