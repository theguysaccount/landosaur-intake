"""Measure native vs Firecrawl-assisted verification on the same approved county sources."""

import argparse
from contextlib import contextmanager
from hashlib import sha256
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import socket
import statistics
import subprocess
import threading
import time
from urllib.parse import urlsplit, urlunsplit

from . import county
from .fetch import FetchError
from .runner import CountyFetcher, ReplayFetcher, SOURCES, across_sources, comparable_rows, now_utc, read_source


@contextmanager
def approved_html(fetchers):
    routes = {}
    errors = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            target = routes.get(self.path)
            if target is None:
                self.send_error(404)
                return
            key, origin = target
            try:
                content = fetchers[key].bytes(origin)
            except (FetchError, OSError) as error:
                errors[self.path] = error
                self.send_error(503)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", routes, errors
        finally:
            server.shutdown()
            worker.join()


def local_call(port, method, path, data=None, timeout=35):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        if data is None:
            connection.request(method, path)
        else:
            connection.request(method, path, json.dumps(data), {"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


@contextmanager
def firecrawl_service(binary):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    start = time.perf_counter()
    env = {**os.environ, "FIRECRAWL_CLOUD": "off"}
    command = [binary, "--browser", "never", "serve", "--host", "127.0.0.1", "--port", str(port), "--allow-private"]
    process = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = start + 5
        while time.perf_counter() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Firecrawl Local could not start")
            try:
                status, _ = local_call(port, "GET", "/health", timeout=.2)
                if status == 200:
                    break
            except (OSError, ValueError, http.client.HTTPException):
                pass
            time.sleep(.02)
        else:
            raise RuntimeError("Firecrawl Local health check timed out")
        yield port, time.perf_counter() - start
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


ATHENS_PAGE = re.compile(re.escape(county.ATHENS_OH_VACANT) + r"page/[1-9]\d*/$")
ATHENS_PROPERTY = re.compile(r"https://athenscountylandbank\.com/property/[a-z0-9-]+/$")


class CatalogExtraction:
    def __init__(self, key, port, bridge):
        self.key = key
        self.port = port
        self.base, self.routes, self.errors = bridge
        self.pages = 0

    def read(self, url):
        if url != SOURCES[self.key].url and not (self.key == "athens" and ATHENS_PAGE.fullmatch(url)):
            raise FetchError("outside the approved catalog paths")
        parts = urlsplit(url)
        official = f"{parts.scheme}://{parts.netloc}"
        prefix = "/catalog/" + self.key
        path = prefix + parts.path
        self.routes[path] = (self.key, url)
        status, response = local_call(self.port, "POST", "/v2/scrape", {
            "url": self.base + path, "formats": ["html", "links"], "onlyMainContent": False, "timeout": 30000,
        })
        if path in self.errors:
            raise self.errors[path]
        if status != 200 or response.get("success") is not True:
            raise FetchError("Firecrawl Local extraction failed for " + url)
        data = response["data"]
        if data.get("blocked") or data.get("source") == "firecrawl-cloud":
            raise FetchError("The local Firecrawl result is unavailable")
        self.pages += 1

        def restore_origin(value):
            return value.replace(self.base + prefix, official).replace(self.base, official)

        return restore_origin(data.get("html") or ""), [restore_origin(link) for link in data.get("links", [])]


class WithCleanCatalog:
    def __init__(self, fetch, extractor, seed):
        self.fetch = fetch
        self.extractor = extractor
        self.seed = seed

    def text(self, url, *, form=None):
        if url == self.seed and form is None:
            return self.extractor.read(url)[0]
        return self.fetch.text(url, form=form)

    def __getattr__(self, name):
        return getattr(self.fetch, name)


def verify_athens_links(fetch, extractor):
    remaining = {county.ATHENS_OH_VACANT}
    seen = set()
    links = set()
    while remaining:
        current = min(remaining)
        remaining.remove(current)
        seen.add(current)
        if len(seen) > 8:
            raise FetchError("Athens catalog grew beyond the benchmark pagination scope")
        _, found = extractor.read(current)
        for link in found:
            parts = urlsplit(link)
            url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            if ATHENS_PAGE.fullmatch(url) and url not in seen:
                remaining.add(url)
            if ATHENS_PROPERTY.fullmatch(url):
                links.add(url)
    if not links or len(links) > 60:
        raise FetchError("Athens catalog grew beyond the benchmark detail-page scope")
    rows = [row for url in sorted(links) if (row := county.parse_athens_oh_offer(fetch.text(url), url))]
    return comparable_rows(rows), {"upstream_total": len(links)}


def run_trial(keys, fetchers, at, port=None):
    def worker(key, bridge=None):
        start = time.perf_counter()
        source = SOURCES[key]
        fetch = fetchers[key]
        extraction = None if port is None else CatalogExtraction(key, port, bridge)
        if extraction is None:
            rows, info = read_source(source, fetch, at)
        elif key == "athens":
            rows, info = verify_athens_links(fetch, extraction)
        else:
            rows, info = read_source(source, WithCleanCatalog(fetch, extraction, source.url), at)
        return {
            "seconds": time.perf_counter() - start,
            "county_requests": getattr(fetch, "requests", None),
            "html_pages_extracted": extraction.pages if extraction is not None else 0,
            "rows": len(rows),
            "upstream_total": info.get("upstream_total"),
            "result_digest": sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest(),
        }

    if port is None:
        start = time.perf_counter()
        result = across_sources(keys, worker)
        return {"seconds": time.perf_counter() - start, "sources": result}
    with approved_html(fetchers) as bridge:
        start = time.perf_counter()
        result = across_sources(keys, lambda key: worker(key, bridge))
        return {"seconds": time.perf_counter() - start, "sources": result}


def compare(keys, binary, replays):
    at = now_utc()
    native = {key: CountyFetcher(SOURCES[key]) for key in keys}
    hybrid = {key: CountyFetcher(SOURCES[key]) for key in keys}
    baseline = run_trial(keys, native, at)
    pairs = []
    with firecrawl_service(binary) as (port, startup):
        candidate = run_trial(keys, hybrid, at, port=port)
        for _ in range(replays):
            replay = {key: ReplayFetcher(native[key].responses, hybrid[key].responses) for key in keys}
            direct = run_trial(keys, replay, at)
            assisted = run_trial(keys, replay, at, port=port)
            pairs.append((direct, assisted))
    same = {key: baseline["sources"][key]["result_digest"] == candidate["sources"][key]["result_digest"] for key in keys}
    replay_results = {
        "runs": len(pairs),
        "native_median_seconds": statistics.median(pair[0]["seconds"] for pair in pairs) if pairs else None,
        "assisted_median_seconds": statistics.median(pair[1]["seconds"] for pair in pairs) if pairs else None,
        "same_results": all(left["sources"][key]["result_digest"] == right["sources"][key]["result_digest"]
                            for left, right in pairs for key in keys) if pairs else None,
    }
    return {"checked_at": at.isoformat(), "native": baseline, "firecrawl_assisted": candidate,
            "firecrawl_startup_seconds": startup, "live_result_parity": same, "saved_response_comparison": replay_results}


def source_keys(value):
    selected = value.split(",")
    if not selected or len(set(selected)) != len(selected) or any(key not in SOURCES for key in selected):
        raise argparse.ArgumentTypeError("choose comma-separated keys from " + ", ".join(SOURCES))
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=source_keys, default=list(SOURCES))
    parser.add_argument("--firecrawl", default=shutil.which("firecrawl-local"))
    parser.add_argument("--replays", type=int, default=5)
    args = parser.parse_args()
    if not args.firecrawl:
        parser.error("install Firecrawl Local or pass --firecrawl /path/to/firecrawl-local")
    if args.replays < 0:
        parser.error("--replays must be zero or positive")
    binary = str(Path(args.firecrawl).resolve())
    version = subprocess.check_output([binary, "--version"], text=True, timeout=10).strip()
    result = compare(args.sources, binary, args.replays)
    print(json.dumps({"firecrawl": version, **result}, indent=2))


if __name__ == "__main__":
    main()
