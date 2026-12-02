"""Read county sale rosters using Landosaur's intake."""

import argparse
import json

from .runner import SOURCES, county_run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", action="append", choices=SOURCES)
    parser.add_argument("--listings", action="store_true", help="Include normalized records as well as counts")
    args = parser.parse_args()
    keys = list(dict.fromkeys(args.source or SOURCES))
    result = {}
    for key, (rows, info) in county_run(keys).items():
        result[key] = {"agency": SOURCES[key].name, "official_url": SOURCES[key].url,
                       "records": len(rows), "upstream_total": info.get("upstream_total")}
        if args.listings:
            result[key]["listings"] = rows
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
