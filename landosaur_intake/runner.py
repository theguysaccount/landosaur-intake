"""Run the official county adapters and build the read-only comparison inputs."""

from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
import datetime
import json
import urllib.parse

from . import county
from .fetch import FetchError, Fetcher

Source = namedtuple("Source", ["name", "url", "hosts", "adapter"])
SOURCES = {
    "hoke": Source("Hoke County, NC", county.HOKE_NC_URL, ("hokecounty.net",), county.hoke_surplus),
    "athens": Source("Athens County Land Bank, OH", county.ATHENS_OH_VACANT,
                     ("athenscountylandbank.com",), county.athens_oh_landbank),
    "muskegon": Source("Muskegon County, MI", county.MUSKEGON_MI_SALE,
                       ("co.muskegon.mi.us", "maps.muskegoncountygis.com"), county.muskegon_mi_residential),
    "luzerne": Source("Luzerne County, PA", county.LUZERNE_PA_REPO,
                      ("luzernecountytaxclaim.com", "gis.luzernecounty.org"), county.luzerne_pa_repository),
}


def check_source_url(source, url):
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or not any(host == base or host.endswith("." + base) for base in source.hosts):
        raise FetchError("outside this county pilot's HTTPS origins: " + parts.netloc)


class CountyFetcher(Fetcher):
    """Use Landosaur's network rules and retain approved response bodies only in memory."""

    def __init__(self, source, *, pause=1.0):
        super().__init__(pause=pause, tries=2, timeout=18)
        self.source = source
        self.responses = {}

    def allowed(self, url):
        check_source_url(self.source, url)
        return super().allowed(url)

    def _read(self, url, data, limit):
        check_source_url(self.source, url)
        return super()._read(url, data, limit)

    def _get(self, url, check_robots=True, tries=None, data=None, limit=None):
        key = (url, data)
        if check_robots and key in self.responses:
            return self.responses[key]
        content = super()._get(url, check_robots=check_robots, tries=tries, data=data, limit=limit)
        if check_robots:
            self.responses[key] = content
        return content


class ReplayFetcher(Fetcher):
    def __init__(self, *captures):
        self.captures = captures

    def _get(self, url, check_robots=True, tries=None, data=None, limit=None):
        for capture in self.captures:
            if (url, data) in capture:
                return capture[url, data]
        raise FetchError("no robots-approved saved response for " + url)


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def across_sources(sources, worker):
    with ThreadPoolExecutor(max_workers=min(4, len(sources))) as pool:
        return dict(zip(sources, pool.map(worker, sources)))


def comparable_rows(rows):
    return sorted(rows, key=lambda row: row["id"])


def read_source(source, fetch, at):
    rows, info = source.adapter(fetch, at, lambda message: None)
    return comparable_rows(rows), info


def county_run(sources=SOURCES):
    at = now_utc()
    return across_sources(sources, lambda key: read_source(SOURCES[key], CountyFetcher(SOURCES[key]), at))
