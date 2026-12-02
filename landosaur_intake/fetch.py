"""Polite HTTP for agency crawls with per-origin robots checks, pacing, and bounded responses."""
from http.cookiejar import CookieJar
import json
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config


class FetchError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


PERCENT_ESCAPE = re.compile(r"%([0-9a-fA-F]{2})")
UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
MAX_ROBOTS_BYTES = 2 * 1024 * 1024


def robots_path(path):
    encoded = urllib.parse.quote(path, safe="/?:@!$&'()*+,-.;=_~%")
    return PERCENT_ESCAPE.sub(
        lambda m: chr(int(m[1], 16)) if chr(int(m[1], 16)) in UNRESERVED else m[0].upper(),
        encoded,
    )


class Robots:
    def __init__(self, text):
        self.rules = []
        self.delay = 0
        agents, entries = [], []
        groups = []
        for raw in text.splitlines():
            key, _, value = raw.partition("#")[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if entries:
                    groups.append((agents, entries))
                    agents, entries = [], []
                if value:
                    agents.append(value.lower())
            elif agents and key in ("allow", "disallow", "crawl-delay", "request-rate"):
                entries.append((key, value))
        groups.append((agents, entries))
        product = config.ROBOTS_AGENT.lower()
        matching = [entries for agents, entries in groups if product in agents]
        if not matching:
            matching = [entries for agents, entries in groups if "*" in agents]
        for entries in matching:
            for key, value in entries:
                if not value:
                    continue
                if key in ("allow", "disallow") and value.startswith("/"):
                    path = robots_path(value)
                    exact = path.endswith("$")
                    if exact:
                        path = path[:-1]
                    pattern = ".*".join(re.escape(piece) for piece in path.split("*"))
                    specificity = len(PERCENT_ESCAPE.sub("x", path).replace("*", ""))
                    self.rules.append((specificity, key == "allow", re.compile(pattern + ("$" if exact else ""))))
                elif key == "crawl-delay" and re.fullmatch(r"\d+(?:\.\d+)?", value):
                    self.delay = max(self.delay, float(value))
                elif key == "request-rate":
                    rate = re.fullmatch(r"(\d+)\s*/\s*(\d+)", value)
                    if rate and int(rate[1]):
                        self.delay = max(self.delay, int(rate[2]) / int(rate[1]))

    def allows(self, parts):
        path = robots_path((parts.path or "/") + ("?" + parts.query if parts.query else ""))
        matched = [(length, allow) for length, allow, regex in self.rules if regex.match(path)]
        return max(matched, default=(0, True))[1]


class _CrawlHosts:
    def __init__(self):
        self.robots = {}
        self.robots_locks = {}
        self.request_locks = {}
        self.next_request = {}
        self.lock = threading.Lock()


class Fetcher:
    def __init__(self, pause=1.0, tries=3, timeout=60, max_bytes=20000000, log=print, *, hosts=None):
        self.pause = pause
        self.tries = tries
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.log = log
        self.requests = 0
        self._hosts = hosts or _CrawlHosts()
        self._opener = urllib.request.build_opener(NoRedirect())
        self._platform_opener = None
        self._cookies = None
        if sys.platform == "darwin":
            try:
                import truststore
            except ImportError:
                pass
            else:
                # Use the macOS trust service to validate agencies with incomplete certificate chains.
                context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                self._platform_opener = urllib.request.build_opener(
                    NoRedirect(), urllib.request.HTTPSHandler(context=context),
                )

    def new_session(self):
        """Keep guest cookies private to one adapter while sharing host rules and pacing."""
        return Fetcher(self.pause, self.tries, self.timeout, self.max_bytes, self.log, hosts=self._hosts)

    def enable_cookies(self):
        """Retain site cookies for public forms that require a guest session."""
        if self._cookies is None:
            self._cookies = CookieJar()
            self._opener.add_handler(urllib.request.HTTPCookieProcessor(self._cookies))
            if self._platform_opener is not None:
                self._platform_opener.add_handler(urllib.request.HTTPCookieProcessor(self._cookies))

    @staticmethod
    def _origin(parts):
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise FetchError("unsupported source URL")
        return "%s://%s" % (parts.scheme, parts.netloc.lower())

    def allowed(self, url):
        parts = urllib.parse.urlsplit(url)
        origin = self._origin(parts)
        host = parts.hostname.rstrip(".")
        if host == "publicsurplus.com" or host.endswith(".publicsurplus.com"):
            raise FetchError(f"{origin} requires written permission for automated collection")
        hosts = self._hosts
        with hosts.lock:
            lock = hosts.robots_locks.setdefault(origin, threading.Lock())
        with lock:
            if origin not in hosts.robots:
                try:
                    raw = self._get(origin + "/robots.txt", check_robots=False, tries=2, limit=MAX_ROBOTS_BYTES)
                    text = raw.decode("utf-8-sig", "replace")
                    if re.match(r"\s*<", text):
                        raise FetchError("expected plain-text robots rules")
                    hosts.robots[origin] = Robots(text)
                except FetchError as exc:
                    if exc.status in (404, 410):
                        hosts.robots[origin] = Robots("")
                    else:
                        hosts.robots[origin] = FetchError("robots.txt unreadable for %s (%s)" % (origin, exc), exc.status)
            policy = hosts.robots[origin]
        if isinstance(policy, FetchError):
            raise policy
        return policy.allows(parts)

    def _request(self, url, origin, data, limit):
        hosts = self._hosts
        with hosts.lock:
            lock = hosts.request_locks.setdefault(origin, threading.Lock())
        with lock:
            policy = hosts.robots.get(origin)
            delay = max(self.pause, policy.delay if isinstance(policy, Robots) else 0)
            time.sleep(max(0, hosts.next_request.get(origin, 0) - time.monotonic()))
            hosts.next_request[origin] = time.monotonic() + delay
            self.requests += 1
            return self._read(url, data, limit)

    def _read(self, url, data, limit):
        req = urllib.request.Request(url, data=data, headers={"User-Agent": config.USER_AGENT, "Accept": "*/*"})
        try:
            response = self._opener.open(req, timeout=self.timeout)
        except urllib.error.URLError as exc:
            if self._platform_opener is None or not isinstance(exc.reason, ssl.SSLCertVerificationError):
                raise
            response = self._platform_opener.open(req, timeout=self.timeout)
        with response:
            body = response.read(limit + 1)
        if len(body) > limit:
            raise FetchError("%s is larger than %d bytes" % (url, limit))
        return body

    def _download(self, url, check_robots, data, limit):
        for _ in range(6):
            parts = urllib.parse.urlsplit(url)
            origin = self._origin(parts)
            if check_robots and not self.allowed(url):
                raise FetchError("robots.txt disallows %s" % url)
            try:
                return self._request(url, origin, data, limit)
            except urllib.error.HTTPError as error:
                status, target = error.code, error.headers.get("Location")
                try:
                    # Esri's public feature-service gateways return "Invalid URL" for the
                    # nonexistent robots.txt route. Other access and robots errors fail closed.
                    if (not check_robots and status == 403 and parts.path == "/robots.txt"
                            and re.fullmatch(r"services\d*\.arcgis\.com", parts.hostname)
                            and error.read(64).strip() == b"Invalid URL"):
                        return b""
                finally:
                    error.close()
                if status not in (301, 302, 303, 307, 308) or not target:
                    raise FetchError("HTTP %s from %s%s" % (status, origin, parts.path), status) from error
                url = urllib.parse.urljoin(url, target)
                if status in (301, 302, 303):
                    data = None
        raise FetchError("too many redirects for %s" % url)

    def _get(self, url, check_robots=True, tries=None, data=None, limit=None):
        attempts = tries or self.tries
        for attempt in range(attempts):
            try:
                return self._download(url, check_robots, data, limit or self.max_bytes)
            except FetchError as exc:
                if exc.status is None or exc.status in (400, 401, 403, 404, 410, 451) or attempt + 1 == attempts:
                    raise
            except OSError as exc:
                if attempt + 1 == attempts:
                    raise FetchError("%s: %s" % (url, str(exc)[:200])) from exc
            time.sleep(3 * (attempt + 1))

    def text(self, url, *, form=None):
        body = urllib.parse.urlencode(form).encode() if form is not None else None
        return self._get(url, data=body).decode("utf-8-sig", "replace")

    def bytes(self, url, *, limit=None):
        return self._get(url, limit=limit)

    def json(self, url, *, form=None, payload=None):
        if form is not None and payload is not None:
            raise ValueError("pass either form fields or a JSON payload")
        body = urllib.parse.urlencode(form).encode() if form is not None else None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode()
        try:
            return json.loads(self._get(url, data=body).decode("utf-8-sig", "replace"))
        except ValueError as exc:
            raise FetchError("%s did not return JSON (%s)" % (url, exc)) from exc
