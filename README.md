# Landosaur Intake

Read official county land catalogs, match offers to the parcel evidence available from each agency, and measure the whole intake. This MIT-licensed kit comes from the intake behind [Landosaur](https://landosaur.com/).

For county watchlists, listing activity, private feeds and CSV exports, see [Landosaur Verified Updates](https://landosaur.com/verified-updates/).

The four examples cover Hoke County surplus bids, Athens County Land Bank offers, Muskegon County residential vacant-land reports, and the Luzerne County tax repository. The fetcher checks robots.txt before agency content and after content redirects, spaces requests by origin, and stops when a site's robots rules cannot be read. Follow each publisher's terms when reusing its information.

## Run an intake

Use Python 3.10 or newer.

~~~sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
python -m landosaur_intake --source hoke --source athens
~~~

Add `--listings` for normalized records with parcel IDs, source references, and the sale terms that the county publishes. Run the network checks and parsers' unit tests locally with `python -m unittest discover -s tests`.

## Reproduce the Firecrawl comparison

Install the reviewed [Firecrawl Local](https://github.com/firecrawl/firecrawl/tree/main/apps/local) release, then run both methods.

~~~sh
cargo install firecrawl-local --version 0.1.1 --locked
python -m landosaur_intake.benchmark --firecrawl "$(command -v firecrawl-local)" > benchmark.json
~~~

Both methods use Landosaur's county fetcher and validation. Firecrawl Local receives only permitted catalog HTML through a loopback connection, with its cloud and browser features disabled. For Athens, it discovers detail-page links that Landosaur then independently checks on the agency site. For the other three feeds it cleans the catalog before Landosaur reads it. The benchmark reports total county requests, elapsed time, row parity and the median of five replays on the same recorded responses. Saved agency responses stay in memory.

Use `--sources hoke,athens` for a smaller trial. A fresh run reflects the agency inventory and network conditions at the time of the run.

### December 2, 2026 result

| Measure | Landosaur intake | Firecrawl Local 0.1.1 with Landosaur verification |
| --- | ---: | ---: |
| Four-source live run, including Firecrawl startup | 12.16 s | 17.38 s |
| County requests, including robots checks | 27 | 32 |
| Rows returned by the county adapters | 694 | 694 |
| Median on the same saved responses, five runs | 0.432 s | 0.428 s |

Landosaur used **30% less elapsed time** on those four live county feeds. The extra requests were Athens detail pages, where the agency supplied no additional eligible offers. The two methods returned the same rows. The live measurements and the saved-response replays answer different questions about the intake, so both are included in the report.

Firecrawl's [December 2 release announcement](https://www.firecrawl.dev/changelog) uses its self-hosted server as its comparison baseline. This kit times the county discovery and verification workflow, including the live network requests required by the source policies.

The [public verification run](benchmarks/2026-12-02.json) includes per-county timings, request counts and result digests.
