"""Four official county adapters from Landosaur's December 2, 2026 benchmark."""

import datetime
import hashlib
import html
import io
import json
import math
import re
import urllib.parse


class StructureError(Exception):
    """The source answered, but not in the shape this adapter knows. Last good data is kept."""


def clean(text):
    text = re.sub(r"(?is)<br\s*/?>", " ", text or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return " ".join(html.unescape(text).replace("\xa0", " ").split())


def number(text):
    if text is None:
        return None
    m = re.search(r"-?[\d,]*\.?\d+", str(text))
    if not m:
        return None
    try:
        v = float(m.group(0).replace(",", ""))
    except ValueError:
        return None
    return v if v > 0 else None


def fact(topic, value, url, note=""):
    """url may be "=" (the listing's own page), "@key" (a URLS entry) or "@outline" (computed from the listing)."""
    f = {"topic": topic, "value": str(value), "url": url}
    if note:
        f["note"] = note
    return f


def _ring_contains_point(ring, point):
    x, y = point
    inside = False
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        if min(x0, x1) <= x <= max(x0, x1) and min(y0, y1) <= y <= max(y0, y1):
            cross = (x - x0) * (y1 - y0) - (y - y0) * (x1 - x0)
            if abs(cross) <= 1e-14:
                return True
        if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def rings_acres(rings):
    """Estimate WGS84 parcel area, using ring nesting to account for holes and separate tracts."""
    rings = [ring for ring in rings or [] if len(ring) >= 3]
    if not rings:
        return None
    lon_ref = rings[0][0][0]
    measured = []
    for ring in rings:
        ring = [(lon_ref + ((lon - lon_ref + 180) % 360 - 180)
                 if abs(lon - lon_ref) > 180 else lon, lat) for lon, lat in ring]
        area = ring_area(ring)
        if not area:
            continue
        xs, ys = zip(*ring)
        bounds = (min(xs), min(ys), max(xs), max(ys))
        latitude = math.radians(sum(ys) / len(ys))
        measured.append((area, bounds, ring, area * math.cos(latitude)))

    total = 0.0
    enclosing = []
    for _, (west, south, east, north), ring, area in sorted(measured, reverse=True, key=lambda row: row[0]):
        depth = sum(
            outer_west <= west and outer_south <= south and outer_east >= east and outer_north >= north
            and all(_ring_contains_point(outer, point) for point in ring)
            for (outer_west, outer_south, outer_east, outer_north), outer in enclosing
        )
        total += -area if depth % 2 else area
        enclosing.append(((west, south, east, north), ring))
    acres = total * math.radians(1) ** 2 * 6378137.0 ** 2 / 4046.8564224
    return round(acres, 4) if acres > 0.001 else None


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def ring_centroid(ring):
    """Area-weighted centroid of a closed lon/lat ring; falls back to the vertex mean."""
    # Work near zero so multiplication of full longitude and latitude cannot swamp a small parcel's area.
    lon_ref, lat_ref = ring[0]
    a = cx = cy = 0.0
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        x0, y0 = x0 - lon_ref, y0 - lat_ref
        x1, y1 = x1 - lon_ref, y1 - lat_ref
        cross = x0 * y1 - x1 * y0
        a += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    if abs(a) < 1e-14:
        return (sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring))
    return (lon_ref + cx / (3 * a), lat_ref + cy / (3 * a))


def ring_area(ring):
    if not ring:
        return 0.0
    lon_ref, lat_ref = ring[0]
    return abs(sum((x0 - lon_ref) * (y1 - lat_ref) - (x1 - lon_ref) * (y0 - lat_ref)
                   for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]))) / 2.0


def simplify(rings, max_points=240):
    out = []
    for ring in rings:
        pts = [(round(p[0], 6), round(p[1], 6)) for p in ring]
        if len(pts) > max_points:
            step = len(pts) / float(max_points)
            pts = [pts[int(i * step)] for i in range(max_points)] + [pts[0]]
        out.append(pts)
    return out


def apply_geometry(listing, rings, source_url, source_name, *, matched_by="parcel number"):
    rings = [r for r in rings if len(r) >= 3]
    if not rings:
        return
    main = max(rings, key=ring_area)
    lon, lat = ring_centroid(main)
    if not ((-180 <= lon <= -60 and 15 <= lat <= 72) or (172 <= lon <= 180 and 51 <= lat <= 53.5)):
        return
    listing["lat"], listing["lon"] = round(lat, 6), round(lon, 6)
    listing["geometry"] = simplify(rings)
    listing["facts"].append(fact("parcel_outline", f"Outline from the {source_name} GIS, matched by {matched_by}", "@outline", "outline"))


def one_parcel_url(endpoint, where, fields="*"):
    """A short query URL for one parcel's outline, so a reader can check it."""
    return endpoint + "?" + urllib.parse.urlencode({"f": "json", "where": where, "outFields": fields, "outSR": "4326",
                                                    "returnGeometry": "true"})


def quote_list(values):
    return ",".join("'%s'" % v.replace("'", "''") for v in values)


def _arcgis_query(fetch, gis_url, where, out_fields, count=500, extra=None, *, post=False):
    params = {
        "f": "json", "where": where, "outFields": out_fields,
        "outSR": "4326", "returnGeometry": "true", "geometryPrecision": "6",
    }
    if count is not None:
        params["resultRecordCount"] = str(count)
    if extra:
        params.update(extra)
    data = fetch.json(gis_url, form=params) if post else fetch.json(gis_url + "?" + urllib.parse.urlencode(params))
    if not isinstance(data, dict) or "features" not in data:
        raise StructureError("ArcGIS response changed for %s" % gis_url)
    return data["features"]


HOKE_NC_URL = "https://hokecounty.net/474/Surplus-Properties-for-Sale"


def parse_hoke_surplus(page, now, warn):
    for table in re.findall(r"<table\b[^>]*>(.*?)</table>", page, re.I | re.S):
        headings = clean(table)
        if "Approximate Acreage" in headings and "Minimum Bid" in headings and "Parcel Number" in headings:
            break
    else:
        raise StructureError("Hoke County surplus bid table is missing")

    listings = []
    for line in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.I | re.S):
        fields = [clean(cell) for cell in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", line, re.I | re.S)]
        if len(fields) != 7:
            continue
        _, pin, area, address, minimum, _, upset = fields
        price = number(minimum)
        if not re.fullmatch(r"\d{5}-\d{2}-\d{2}-\d{3}", pin) or not price:
            continue
        if re.search(r"\b(closed|sold|pending|withdrawn)\b", upset, re.I):
            continue
        # The county labels these rows as vacant land by acreage or as a lot.
        if not re.fullmatch(r"(?:\d*\.?\d+|Lot)", area, re.I):
            continue
        acres = number(area)
        listings.append({
            "id": "nc-hoke-%s" % slug(pin), "source": "hoke-county-nc", "state": "NC",
            "county": "Hoke", "locality": "", "address": address, "apn": pin,
            "title": "%s (%s), Hoke County surplus land" % (address or "Parcel", pin),
            "acres": acres, "price": price, "price_kind": "min_bid",
            "offering": "auction", "status": "auction_terms", "deadline": None,
            "url": HOKE_NC_URL, "lat": None, "lon": None, "geometry": None,
            "facts": [fact("minimum_bid", "$%s" % "{:,.2f}".format(price), HOKE_NC_URL),
                      fact("availability", "Listed on the county's surplus properties for sale table", HOKE_NC_URL)],
            "tags": ["surplus land", "upset bid", "north carolina"],
        })
    return listings


def hoke_surplus(fetch, now, warn):
    rows = parse_hoke_surplus(fetch.text(HOKE_NC_URL), now, warn)
    return rows, {"complete": True, "upstream_total": len(rows)}


def pdf_text(fetch, url, *, extraction_mode="layout", checked_sha256=None, max_pages=60, normalize_rotation=False):
    from pypdf import PdfReader

    body = fetch.bytes(url)
    if checked_sha256 and hashlib.sha256(body).hexdigest() != checked_sha256:
        raise StructureError("The PDF changed and needs renewed verification")
    reader = PdfReader(io.BytesIO(body))
    if not 1 <= len(reader.pages) <= max_pages:
        raise StructureError("Unexpected page count for county sale PDF")
    if normalize_rotation:
        for page in reader.pages:
            page.transfer_rotation_to_content()
    return "\n".join(page.extract_text(extraction_mode=extraction_mode) for page in reader.pages)


MUSKEGON_MI_SALE = "https://co.muskegon.mi.us/1435/Residential-Properties"


def muskegon_mi_residential(fetch, now, warn):
    page = fetch.text(MUSKEGON_MI_SALE)
    link = re.search(r'\bhref=["\']([^"\']*/rpt_Residential_Properties_for_Sale\.pdf)["\']', page, re.I)
    if not link:
        raise StructureError("Muskegon's sale page no longer links the residential sale report")
    url = urllib.parse.urljoin(MUSKEGON_MI_SALE, html.unescape(link[1]))
    report = pdf_text(fetch, url)
    if not re.search(r"Residential Properties For Sale\s+\d{1,2}/\d{1,2}/\d{4}", report, re.I):
        raise StructureError("Muskegon's residential sale report header changed")
    rows = []
    for address, pid in re.findall(r"^[ \t]*(.*?)[ \t]{2,}(61-\d{2}-\d{3}-\d{3}-\d{4}-\d{2})"
                                    r"[ \t]+Residential\s*-\s*Vacant Lot[ \t]*$", report, re.I | re.M):
        address = clean(address).title()
        if address == "Vacant":
            address = ""
        rows.append({
            "id": "mi-muskegon-" + pid, "source": "muskegon-mi-landbank",
            "title": "%s, Muskegon County (land bank vacant lot)" % (address or "Parcel " + pid),
            "state": "MI", "county": "Muskegon", "locality": "", "apn": pid,
            "address": address, "acres": None, "price": None, "price_kind": "none",
            "offering": "sale", "status": "listed", "deadline": None, "url": MUSKEGON_MI_SALE,
            "lat": None, "lon": None, "geometry": None,
            "facts": [fact("availability", "Listed for sale as a vacant residential lot by the county land bank", url)],
            "tags": ["land bank vacant lot"],
        })
    if not rows:
        raise StructureError("The Muskegon sale report yielded no vacant residential lots")
    return rows, {"complete": True, "upstream_total": len(rows)}


LUZERNE_PA_REPO = "https://luzernecountytaxclaim.com/repository/"


LUZERNE_PA_PARCELS = "https://gis.luzernecounty.org/server/rest/services/PublicMap/MapServer/1/query"


LUZERNE_PIN = re.compile(r"\b(\d{2})-([A-Z0-9]{3,6})\s*-([A-Z0-9]{3})-([A-Z0-9]{3})-([A-Z0-9]{3})\b")


def luzerne_repo_offers(report, policy, today):
    from calendar import monthrange

    amount = re.search(r"minimum amount that will be accepted for repository bids is \$([\d,.]+)\s+for unimproved parcels",
                       clean(policy), re.I)
    cutoff_policy = re.search(r"for a period of three \(3\) months after the sale", clean(policy), re.I)
    if not amount or not cutoff_policy or not re.search(r"IDENTIFICATION\s+D VALUE\s+LOCATION", report):
        raise StructureError("Luzerne County's repository price rules or roster layout changed")
    floor = number(amount[1])
    if floor is None:
        raise StructureError("Luzerne County repository minimum was not found")
    rows = {}
    for line in report.splitlines():
        match = LUZERNE_PIN.search(line)
        if not match:
            continue
        remaining = line[match.end():]
        if re.search(r"\b(?:driveway|common area|easement|roadway|right.of.way|mineral|leasehold|undivided|pending|withdrawn|removed|sold)\b", remaining, re.I):
            continue
        city, plate, section, lot, suffix = match.groups()
        padded = "%s-%-6s-%s-%s-%s" % (city, plate, section, lot, suffix)
        date = re.search(r"\b(\d{1,2}/\d{1,2}/\d{4})\b", remaining)
        price = None
        if date:
            sold = datetime.datetime.strptime(date[1], "%m/%d/%Y").date()
            year, month = divmod(sold.year * 12 + sold.month - 1 + 3, 12)
            after_three_months = datetime.date(year, month + 1, min(sold.day, monthrange(year, month + 1)[1]))
            if today >= after_three_months:
                price = floor
        parts = re.split(r"[ \t]{2,}", remaining.strip())
        address = next((clean(v) for v in parts[1:] if v.strip() and not re.match(r"\d{1,2}/\d{1,2}/\d{4}", v)), "")
        rows[padded] = ("-".join(match.groups()), address, price)
    if not rows:
        raise StructureError("Luzerne County's current repository parcel IDs could not be read")
    return rows


def luzerne_pa_repository(fetch, now, warn):
    from zoneinfo import ZoneInfo

    page = fetch.text(LUZERNE_PA_REPO)
    links = {clean(label): urllib.parse.urljoin(LUZERNE_PA_REPO, html.unescape(href))
             for href, label in re.findall(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.{0,550}?)</a>',
                                           page, re.I | re.S)}
    policy = links.get("Repository Policy")
    url = next((href for label, href in links.items() if label.startswith("Repository Listing as of")), None)
    if not policy or not url:
        raise StructureError("Luzerne County's current repository list or rules link changed")
    roster = luzerne_repo_offers(pdf_text(fetch, url), pdf_text(fetch, policy),
                                  now.astimezone(ZoneInfo("America/New_York")).date())
    rows, seen, matched = [], set(), set()
    ids = sorted(roster)
    for offset in range(0, len(ids), 200):
        chunk = ids[offset:offset + 200]
        features = _arcgis_query(fetch, LUZERNE_PA_PARCELS, "LONG_PIN IN (%s)" % quote_list(chunk),
                                 "LONG_PIN,Land_FAV,Building_FAV,TOTAL_FAV", count=1000, post=True)
        for feature in features:
            item = feature.get("attributes") or {}
            raw_id = item.get("LONG_PIN")
            if raw_id not in roster:
                continue
            matched.add(raw_id)
            land = number(item.get("Land_FAV"))
            if raw_id in seen or str(item.get("Building_FAV")).strip() != "0" or not land or number(item.get("TOTAL_FAV")) != land:
                continue
            pid, address, price = roster[raw_id]
            seen.add(raw_id)
            rings = (feature.get("geometry") or {}).get("rings") or []
            acres = rings_acres(rings)
            facts = [fact("availability", "Available in the county repository with no building value in county assessment records", url)]
            if price is not None:
                facts.append(fact("price", "Published minimum bid for unimproved repository land after the initial sale period. Fees and approvals apply.", policy))
            if acres:
                facts.append(fact("acreage", "%g acres calculated from the county parcel outline" % acres, LUZERNE_PA_REPO, "gis_area"))
            row = {
                "id": "pa-luzerne-" + slug(pid), "source": "luzerne-pa-repository",
                "title": "%s, Luzerne County (vacant repository land)" % (address or "Parcel " + pid),
                "state": "PA", "county": "Luzerne", "locality": "", "apn": pid,
                "address": address, "acres": acres or None, "price": price, "price_kind": "min_bid" if price is not None else "none",
                "offering": "sale", "status": "listed", "deadline": None, "url": LUZERNE_PA_REPO,
                "lat": None, "lon": None, "geometry": None, "facts": facts, "tags": ["tax repository"],
            }
            if rings:
                apply_geometry(row, rings, one_parcel_url(LUZERNE_PA_PARCELS, "LONG_PIN='%s'" % raw_id), "Luzerne County GIS")
            rows.append(row)
    if len(matched) < 0.65 * len(roster):
        raise StructureError("too few Luzerne County repository parcels match the county assessment map")
    return rows, {"complete": True, "upstream_total": len(roster)}


ATHENS_OH_VACANT = "https://athenscountylandbank.com/property-type/vacant-lots/"


def parse_athens_oh_offer(page, url):
    text = clean(page)
    if not re.search(r"Property Type\s+Vacant Lots\s+Property Status\s+For Sale\b", text):
        return None
    metadata = re.search(r'<script\s+type="application/ld\+json">(.*?)</script>', page, re.S)
    area = re.search(r"\bLand Area\s+([\d,]+)\s+sq ft\b", text, re.I)
    square_feet = number(area[1]) if area else None
    if not metadata or not square_feet:
        raise StructureError("Athens County Land Bank's vacant lot fields changed")
    item = json.loads(metadata[1])
    description = item.get("description") or ""
    pins = re.search(r"Parcel number\(s\):\s*([A-Z]\d{12}(?:\s*,\s*[A-Z]\d{12})*)\b", description)
    identity = item.get("name")
    if item.get("@type") != "Place" or not identity or not pins or item.get("url", "").rstrip("/") != url.rstrip("/"):
        raise StructureError("Athens County Land Bank's exact lot identifiers changed")
    parcel_ids = re.findall(r"[A-Z]\d{12}", pins[1])
    address = item.get("address") or {}
    geo = item.get("geo") or {}
    lat, lon = geo.get("latitude"), geo.get("longitude")
    if not (isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and 38 < lat < 40 and -84 < lon < -80):
        lat, lon = None, None
    facts = [fact("availability", "Currently offered as vacant land on the official Athens County Land Bank catalog", "="),
             fact("parcel_number", ", ".join(parcel_ids), "=")]
    if len(parcel_ids) > 1:
        facts.append(fact("sale_terms", "The Land Bank lists these parcels together as one acquisition.", "="))
    if re.search(r"\b(?:in|within) the floodplain\b", description, re.I):
        facts.append(fact("restrictions", "The Land Bank identifies the property as being in the floodplain and unsuitable for new construction.", "="))
    return {
        "id": "oh-athens-lra-" + parcel_ids[0].lower(), "source": "athens-oh-landbank", "title": identity + " (Athens County Land Bank)",
        "state": "OH", "county": "Athens", "locality": clean(address.get("addressLocality") or ""),
        "apn": ", ".join(parcel_ids), "address": clean(address.get("streetAddress") or ""),
        "acres": round(square_feet / 43560, 4), "price": None, "price_kind": "none", "offering": "sale",
        "status": "listed", "deadline": None, "url": url, "lat": lat, "lon": lon, "geometry": None,
        "facts": facts, "tags": ["land bank"],
    }


def athens_oh_landbank(fetch, now, warn):
    pending, visited = {ATHENS_OH_VACANT}, set()
    links = set()
    while pending:
        index_url = pending.pop()
        visited.add(index_url)
        page = fetch.text(index_url)
        cards = re.split(r'<div class="item-listing-wrap[^>]+data-hz-id="\d+"[^>]*>', page)[1:]
        if not cards:
            raise StructureError("Athens County Land Bank's vacant inventory cards changed")
        for card in cards:
            heading = re.search(r'<h2\b[^>]*class="item-title[^"]*"[^>]*>\s*<a\b[^>]+href="(https://athenscountylandbank\.com/property/[a-z0-9-]+/)"', card)
            if heading and re.search(r'class="label-status[^>]*>\s*For Sale\s*</a>', card):
                links.add(heading[1])
        pages = re.findall(r'\bclass="page-link"\s+href="(' + re.escape(ATHENS_OH_VACANT) + r'page/\d+/)"', page)
        pending.update(set(pages) - visited)
    rows = [row for url in sorted(links) if (row := parse_athens_oh_offer(fetch.text(url), url))]
    return rows, {"complete": True, "upstream_total": len(links)}
