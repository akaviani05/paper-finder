"""Small same-origin HTTP adapter for the PaperFinder workspace."""
import json
import logging
import mimetypes
import re
import shutil
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .model import doi, integer
from .providers import ProviderError, discovery_options
from .service import add_paper, paper_input, perform_job
from .store import PROJECT, json_text

WEB = PROJECT / "web"
ASSETS = {"/" + item.name: item for item in WEB.iterdir() if item.is_file()}
ASSETS["/"] = WEB / "index.html"
WRITE_METHODS = {"POST", "PATCH"}
LOGGER = logging.getLogger(__name__)


class Worker:
    def __init__(self, store, client):
        self.store = store
        self.client = client
        self.signal = threading.Event()
        self.stop = threading.Event()
        if not client.offline or client.local_dblp:
            store.recover_jobs(local_dblp_only=client.offline)
            self.thread = threading.Thread(target=self.run, name="provider-worker", daemon=True)
            self.thread.start()

    def queue(self, kind, params, store=None):
        local = self.client.local_dblp and kind == "discover" and params.get("provider") == "dblp"
        if self.client.offline and not local:
            raise ProviderError("Offline mode is enabled. Restart without --offline to use online jobs.")
        job_id = (store or self.store).queue(kind, params)
        self.signal.set()
        return job_id

    def run(self):
        while not self.stop.is_set():
            job = self.store.claim(local_dblp_only=self.client.offline, include_workspace=True)
            if not job:
                self.signal.wait(1.0)
                self.signal.clear()
                continue
            job_id, kind, data, workspace = job

            def progress(message):
                self.store.job_state(job_id, "running", message)

            try:
                message = perform_job(self.store.for_workspace(workspace), self.client, job_id, kind, data, progress)
                self.store.job_state(job_id, "complete", message)
            except (ProviderError, LookupError, ValueError) as error:
                self.store.job_state(job_id, "failed", str(error))
            except Exception:
                LOGGER.exception("Background job %s failed", job_id)
                self.store.job_state(job_id, "failed", "Unexpected provider data. Check the server log.")


class LibraryServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, store, client, origin):
        self.store = store
        self.client = client
        self.public_origin = origin
        super().__init__(address, Handler)
        self.worker = Worker(store, client)

    def server_close(self):
        if hasattr(self, "worker"):
            self.worker.stop.set()
            self.worker.signal.set()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = "PaperFinder/1.0"

    def do_GET(self):
        self.dispatch()

    def do_HEAD(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def do_PATCH(self):
        self.dispatch()

    def allowed_origin(self):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        if self.server.public_origin and host == urlsplit(self.server.public_origin).netloc:
            return self.server.public_origin
        if host in {f"localhost:{port}", f"127.0.0.1:{port}"} or (
            port == 80 and host in {"localhost", "127.0.0.1"}
        ):
            return f"http://{host}"
        return None

    def dispatch(self):
        try:
            origin = self.allowed_origin()
            if not origin or (self.command in WRITE_METHODS and self.headers.get("Origin") not in (None, origin)):
                return self.error(HTTPStatus.FORBIDDEN, "Request origin is not allowed.")
            path = urlsplit(self.path)
            self.route(path.path, {key: values[-1] for key, values in parse_qs(path.query).items()})
        except (BrokenPipeError, ConnectionResetError):
            return
        except LookupError as error:
            self.error(HTTPStatus.NOT_FOUND, str(error))
        except ProviderError as error:
            self.error(HTTPStatus.CONFLICT, str(error))
        except (ValueError, TypeError) as error:
            self.error(HTTPStatus.BAD_REQUEST, str(error))
        except Exception:
            LOGGER.exception("Request failed")
            self.error(HTTPStatus.INTERNAL_SERVER_ERROR, "The request could not be completed.")

    def data(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Send a JSON request.")
        length = integer(self.headers.get("Content-Length"), minimum=1, maximum=250_000)
        if length is None:
            raise ValueError("Request body is missing.")
        value = json.loads(self.rfile.read(length))
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object.")
        return value

    def headers_for(self, code, media, length, *, cache=False, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "public, max-age=300" if cache else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; "
                         "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def json(self, data, code=HTTPStatus.OK):
        body = json_text(data).encode()
        self.headers_for(code, "application/json; charset=utf-8", len(body))
        if self.command != "HEAD":
            self.wfile.write(body)

    def error(self, code, message):
        self.json({"error": message}, code)

    def file(self, file, media=None):
        with file.open("rb") as stream:
            media = media or mimetypes.guess_type(file)[0] or "application/octet-stream"
            size = file.stat().st_size
            if media != "application/pdf":
                self.headers_for(HTTPStatus.OK, media, size, cache=file.suffix != ".html")
                if self.command != "HEAD":
                    shutil.copyfileobj(stream, self.wfile, length=64 * 1024)
                return
            extra = {"Accept-Ranges": "bytes"}
            start, end = 0, size - 1
            status = HTTPStatus.OK
            requested = self.headers.get("Range")
            if requested:
                match = re.fullmatch(r"bytes=(\d{0,19})-(\d{0,19})", requested)
                if match and match[1]:
                    start = int(match[1])
                    if match[2]:
                        end = min(end, int(match[2]))
                elif match and match[2]:
                    start = max(0, size - int(match[2]))
                if not match or not any(match.groups()) or start > end:
                    self.headers_for(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, media, 0,
                                     extra={"Content-Range": f"bytes */{size}"})
                    return
                status = HTTPStatus.PARTIAL_CONTENT
                extra["Content-Range"] = f"bytes {start}-{end}/{size}"
            remaining = end - start + 1
            self.headers_for(status, media, remaining, extra=extra)
            if self.command != "HEAD":
                stream.seek(start)
                while remaining and (chunk := stream.read(min(remaining, 64 * 1024))):
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

    def route(self, path, options):
        store, client, worker = self.server.store, self.server.client, self.server.worker
        reading = self.command in ("GET", "HEAD")
        if reading and path in ASSETS:
            return self.file(ASSETS[path])
        if reading and path == "/runtime.json":
            return self.json({"mode": "server", "offline": client.offline, "local_dblp": bool(client.local_dblp),
                              "token_sync": True})
        if self.command == "POST" and path == "/api/browser":
            return self.json({"token": store.create_browser_workspace()}, HTTPStatus.CREATED)
        paper_route = re.fullmatch(r"/api/papers/(\d+)(/pdf)?", path)
        authorization = self.headers.get("Authorization")
        public_pdf = reading and paper_route and paper_route[2]
        if path.startswith("/api/") and (authorization is not None or not public_pdf):
            scheme, _, token = (authorization or "").partition(" ")
            workspace = store.workspace_for_token(token) if scheme.lower() == "bearer" else None
            if workspace is None:
                return self.error(HTTPStatus.UNAUTHORIZED, "Enter a valid sync token for this server.")
            store = store.for_workspace(workspace)
        if self.command == "POST" and path == "/api/sync":
            copy_library = self.data().get("copy_library", False)
            if type(copy_library) is not bool:
                raise ValueError("copy_library must be true or false.")
            return self.json({"token": store.create_sync(copy_library=copy_library)}, HTTPStatus.CREATED)
        if reading and path == "/api/sync":
            return self.json({"connected": True})
        if reading and path == "/api/overview":
            return self.json(store.overview())
        if reading and path == "/api/papers":
            return self.json(store.list(options))
        if self.command == "POST" and path == "/api/papers":
            data = self.data()
            paper = paper_input(data)
            if not paper["title"] and not client.offline:
                return self.json({"job_id": worker.queue("doi", {"doi": paper["doi"]}, store)}, HTTPStatus.ACCEPTED)
            return self.json(store.paper(add_paper(store, client, data)), HTTPStatus.CREATED)
        if paper_route:
            paper_id = integer(paper_route[1], minimum=1)
            if paper_route[2]:
                if reading:
                    file = store.pdf_path(paper_id)
                    if file:
                        return self.file(file, "application/pdf")
                    raise LookupError("Cached PDF not found.")
                if self.command == "POST":
                    if store.pdf_path(paper_id):
                        return self.json({"cached": True})
                    return self.json({"job_id": worker.queue("pdf", {"paper_id": paper_id}, store)}, HTTPStatus.ACCEPTED)
            elif reading:
                return self.json(store.paper(paper_id))
            elif self.command == "PATCH":
                return self.json(store.change(paper_id, self.data()))
        if path == "/api/sources" and self.command == "POST":
            return self.json(store.source(self.data()), HTTPStatus.CREATED)
        source_route = re.fullmatch(r"/api/sources/(\d+)(/sync)?", path)
        if source_route:
            source_id = integer(source_route[1], minimum=1)
            if self.command == "PATCH" and not source_route[2]:
                return self.json(store.source(self.data(), source_id))
            if self.command == "POST" and source_route[2]:
                extra = self.data()
                source = store.get_source(source_id)
                for key in ("limit", "save", "cited", "enrich"):
                    if key in extra:
                        source[key] = extra[key]
                discovery = discovery_options(source, local_dblp=bool(client.local_dblp))
                discovery["source"] = source_id
                return self.json({"job_id": worker.queue("discover", discovery, store)}, HTTPStatus.ACCEPTED)
        if reading and path == "/api/jobs":
            return self.json(store.jobs())
        if self.command == "POST" and path == "/api/discover":
            discovery = discovery_options(self.data(), local_dblp=bool(client.local_dblp))
            return self.json({"job_id": worker.queue("discover", discovery, store)}, HTTPStatus.ACCEPTED)
        if self.command == "POST" and path == "/api/citations":
            patch = self.data()
            scope = patch.get("scope", "library")
            if scope not in ("library", "catalog"):
                raise ValueError("Unknown citation scope.")
            data = {"scope": scope, "limit": integer(patch.get("limit"), 500, 1, 25_000),
                    "force": patch.get("force") is True}
            return self.json({"job_id": worker.queue("citations", data, store)}, HTTPStatus.ACCEPTED)
        retry = re.fullmatch(r"/api/jobs/(\d+)/retry", path)
        if self.command == "POST" and retry:
            with store.connection() as conn:
                job = conn.execute("SELECT kind,params FROM jobs WHERE id=? AND workspace IS ? AND state='failed'",
                                   (int(retry[1]), store.workspace)).fetchone()
            if not job:
                raise LookupError("Failed job not found.")
            return self.json({"job_id": worker.queue(job["kind"], json.loads(job["params"]), store)}, HTTPStatus.ACCEPTED)
        self.error(HTTPStatus.NOT_FOUND, "Page not found.")


def serve(store, client, host, port, origin):
    with LibraryServer((host, port), store, client, origin) as server:
        browser_host = "127.0.0.1" if host == "0.0.0.0" else host
        print(f"PaperFinder is running at http://{browser_host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
