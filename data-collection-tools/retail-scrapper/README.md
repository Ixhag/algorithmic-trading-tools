# retail-scrapper

A standalone tool that runs on your own computer. It finds publicly listed companies
(SEC and TSX/TSX Venture, plus anything your SEDAR+ scraper exports), checks which ones
sell products at Amazon, Walmart, Target, Canadian Tire and Shoppers Drug Mart, collects
their product data and reviews, and writes a markdown report you can hand to Claude or any
other AI for analysis. No paid APIs, no cloud services.

## Quick start (Windows)

One-time setup, about 10 minutes:

```bat
setup.bat                          :: private Python environment + headless Firefox
notepad .env                       :: SEC contact name + email (setup.bat created this file)
run.bat diagnose amazon Logitech   :: optional: check one store works
schedule.bat                       :: turn on the automatic schedule
```

After that there is nothing to do. One Windows scheduled task wakes up daily:

- **Most days** it checks the date and exits within seconds.
- **Once a week** (`schedule.collect_every_days: 7`) it collects data. Stores only show
  today's prices and stock, and Amazon only shows a handful of reviews without signing in,
  so several snapshots per month give a fuller picture than one.
- **On the last day of each month** it collects once more if the data is over a day old,
  then writes that month's report to `monthly\retail_report_YYYY-MM.md` in the shared reports
  folder (`<repo>\data\retail-scrapper\reports`) and copies it to `latest.md` there.
- **If the computer was off**, the run starts as soon as it is back on, and a missed
  month-end report is written on the next run.
- **Want a report before month end?** Run `run.bat report` any time. It writes
  `on-demand\retail_report_<date>.md` and updates `latest.md` in the shared reports folder; the monthly report
  still comes at month end.

What is refreshed when:

| What | How often |
|---|---|
| Date check (task wakes up) | Daily, 2:17 AM; exits in seconds unless something is due |
| Every product's price, list price, stock, rating and review count (from the stores' listing pages) | Every collection (weekly, plus the last day of the month), first thing in the run |
| Product page and new reviews | Every collection after the listings, for each product whose review count went up; any not reached wait in a queue and go first next run |
| Full product page (UPC, Amazon rank) for unchanged products | Every 28 days (`detail_refresh_days`) |
| Reviews | Every collection, paging back to the previous collection |
| Each brand's full product list per store (all listing pages) | Every collection |
| Each store's robots.txt | Daily (cached in `..\..\data\retail-scrapper\cache\robots\`) |
| Walmart and Target brand-page lists (their sitemaps) | Every 30 days |
| Screening of newly found companies | Up to 400 per collection; no-product companies rechecked every 90 days |
| SEC and TMX company lists | Every 30 days (`refresh_days`) |
| SEC industry codes | Once per company, then cached |
| Monthly report | Last day of the month (or the next run, if missed) |
| On-demand report | Whenever you run `run.bat report` |

To analyse, give `<repo>\data\retail-scrapper\reports\latest.md` to Claude: attach it, or connect that folder in the
Claude desktop app. Each run's log is in `logs\`.

Requirements: Windows, Python 3.10+. `schedule.bat 03:41` picks another time;
`schedule.bat remove` turns the schedule off.

## How it works

| Layer | Code | What it does |
|---|---|---|
| 0. Universe | `universe.py`, `reference\` | Which companies and brands to track |
| 1. Screening | `collectors\__init__.py` | Checks auto-found companies on one store; keeps those with products |
| 2. Collectors | `collectors\` | Search each store for each brand, visit product pages |
| 3. Storage | `storage.py` -> `..\..\data\retail-scrapper\raw\` | Every run appended as Parquet; queried with DuckDB |
| 4. Processing | `processing.py` | De-duplicate, drop incentivized reviews, score tone, compute metrics |
| 5. Report | `report.py` -> `..\..\data\retail-scrapper\reports\` | Markdown written for an AI analyst to read |

### Company universe (`config.yaml` -> `universe.mode`)

- **all** (default): every company listed on NYSE, Nasdaq, NYSE American and Cboe (SEC's
  company list), every TSX and TSX Venture issuer (TMX's free monthly list), every row in
  `reference\sedar_companies.csv`, and `reference\watchlist.csv`.
  With `skip_non_product_industries: true`, banks, insurers, REITs, funds, blank-check
  shells, mining, oil and gas, utilities and transport companies are left out, since they
  have nothing on store shelves. Set it to `false` to include literally everything.
- **consumer**: only consumer-products industries (food, apparel, toys, appliances,
  cosmetics, footwear, electronics peripherals, online sellers; TMX consumer sectors).
- **watchlist**: only `reference\watchlist.csv` (the companies whose filings show Amazon at 10%+ of revenue).

**SEDAR+** has no public bulk download, so the TMX list covers TSX/TSXV-listed issuers
automatically. Put your SEDAR+ scraper's output in `reference\sedar_companies.csv`; it
accepts columns named `ticker`/`symbol`, `company`/`name`/`issuer`, and optional `brands`.

**Brands**: auto-found companies start with their cleaned company name as the brand, which
works for many (Corsair, YETI, Crocs) but not for companies that sell under other names
(Newell sells Sharpie, Rubbermaid). Add those in `reference\brand_overrides.csv`
(`ticker,exchange,company,country,brands,active,notes`, brands separated by `|`).

### Screening

Thousands of listed companies have no consumer products. Before full collection, each
auto-found company is searched once on Amazon (`screening.retailer`). Companies with no
matching products are skipped and re-checked every 90 days. Watchlist and override
companies skip screening.

The first screening of the whole market takes days at polite speeds. It is capped at
`screening.max_per_run` companies per run and resumes where it left off, so a daily
schedule works through everything within a few weeks.

### Time budget

Each run stops starting new companies after `collection.max_hours` (10 in config.yaml). Watchlist
and brand-override companies always go first; other companies
are processed oldest-collected first, so successive weekly runs cycle through everyone. Progress
is saved every few companies; a shutdown or crash loses little.

### Watchlist (collected first, every run)

`reference\watchlist.csv` has 220 companies (215 active, 851 brands), collected first in every run. Inactive: Hour Loop and Pattern (need seller IDs), Olaplex (taken private by Henkel, Jul 2026), Allbirds (sold its shoe business; the ticker is now Smartbird, an AI company) and Roots (taken private, Oct 2026). Groups:

- Amazon at 10%+ of revenue in their SEC filings: Hour Loop, Pattern Group, Emerson Radio,
  Corsair, Hamilton Beach, SharkNinja, Koss, Newell, Crown Crafts, Lifetime Brands, e.l.f.
  Beauty, Prestige Consumer Healthcare, Mattel and Turtle Beach.
- Beauty and personal care: Olaplex, Coty, Estée Lauder, Edgewell, Church & Dwight, BellRing,
  Kimberly-Clark (including the Kenvue brands it acquired in October 2026: Neutrogena,
  Aveeno, Listerine, Tylenol...) and Jamieson Wellness.
- Electronics and peripherals: Arlo, GoPro, Netgear, ACCO Brands (Kensington, PowerA),
  Cricut, Sonos and Logitech.
- Other high-review consumer brands: Crocs, Hasbro, YETI, Helen of Troy, Canada Goose, Spin
  Master and Gildan.

The `notes` column says what each company's filing disclosed.

### Every other listed company, with its real brands

In `all` mode every company listed on NYSE, Nasdaq, NYSE American, Cboe, TSX and TSX
Venture is a candidate (minus banks, REITs, funds, mining, energy, utilities and transport).
Searching stores by company name would miss most products (Procter & Gamble sells as Olay,
Pantene, Gillette...), so each company is mapped to its brands using **Wikidata**, the free
database behind Wikipedia, which records which company owns which brand. That list is
refreshed monthly and saved in `..\..\data\retail-scrapper\cache\wikidata_brands.csv`.

- Wikidata is volunteer-maintained: it has gaps and some stale owners. Block a wrong brand
  in `reference\brand_exclusions.csv` (`ticker,brand,reason`).
- Watchlist companies keep their hand-checked brands. Extra brands Wikidata knows for them
  are listed in `..\..\data\retail-scrapper\cache\brand_suggestions.csv` for you to review and copy over.
- Brands only some companies use (or that Wikidata lacks) can be added for any company in
  `reference\brand_overrides.csv`.

**Hour Loop and Pattern** resell other companies' brands, so they are tracked by their
Amazon seller ID instead of a brand name, and start switched off. To turn one on: open any
Amazon product they sell, click the seller name ("Sold by ..."), copy the value after
`seller=` (or `me=`) in the address bar, put it in place of `SELLER_ID_HERE` and set
`active` to `yes`. Every product that seller lists is then tracked.

### Coverage: every product, every review

Picking a sample of best-sellers would bias the averages (one hit can hide a decline across
the rest of a line), so nothing is sampled:

- **Every product**: all listing pages are read for each brand at each store, every run.
  Listing pages already show each product's price, rating and review count, so the shelf
  data for every product costs only a few requests per brand.
- **Every review**: a product's page and reviews are read whenever its review count went up,
  continuing from where the last read stopped. The first read of a product goes back
  `history_days` (365): a 3-quarter baseline from the start, growing to 4 by itself.
- **Amazon (signed in)**: Amazon serves only 10 review pages per sort, so when a product had
  more new reviews than that, each star rating is read separately to reach further back.
  As a guest, Amazon shows only a handful of reviews per product.

### Shelf first, reviews after (`shelf_first: true`)

Each run works in this order at every store at once:

1. Listing pages for every watchlist brand. This gives price, rating, review count and stock
   for every product (the growth in review count is the sales signal) and is written
   straight away: about 1,000-2,000 pages per store, so hours, not weeks.
2. Product pages and new reviews for the products that need them, from a queue saved in
   `..\..\data\retail-scrapper\cache\pending_<store>.json`, oldest first.
3. The same for automatically found companies, with the time left.

The first review backfill is large and spreads over several runs; the queue carries over, so
each run continues where the last stopped. The sales and price signal is complete from the
first run; review tone fills in as the backfill completes.

### Pages the stores allow (robots.txt)

robots.txt enforcement is OFF by default — the adaptive pacing + learned floor are the
only rate control. `respect_robots: true` turns Disallow checks back on (pages the site
asked crawlers to skip are then logged as "robots.txt disallows" and not fetched);
`respect_crawl_delay: true` turns the site's `Crawl-delay` back into a hard floor on
pacing. Both are independent switches in `config.yaml`. Even with both off, the
collectors use the same URL patterns as before:

- **Walmart** finds products from its brand pages (`/c/brand/<name>`, listed in Walmart's
  brand sitemap), because `/search` is disallowed. Product and review pages are allowed.
- **Target** finds products from its brand pages (`/b/<name>/-/N-...`, from its brand
  sitemap), because `/s?` search is disallowed. Target's data services (redsky, r2d2) are
  disallowed too, so they are never requested directly: the brand page and product page are
  opened in the browser and the product grid and reviews *those pages load for themselves*
  are read, with "load more" clicked about as many times as there are new ratings (8 reviews
  per click, at most `target_review_clicks`). Product details come from the product page's
  own HTML.
- **Canadian Tire** asks for 10 seconds between requests via its robots.txt Crawl-delay.
  By default (`respect_crawl_delay: false`) this is NOT enforced — the adaptive pacing
  and learned floor find a safe rate by probing instead. Set `respect_crawl_delay: true`
  to honor Canadian Tire's requested 10s as a hard floor.

A brand without a brand page at Walmart or Target simply has no products there. Brand pages
are curated by each store, so check coverage once with `run.bat diagnose walmart Corsair` and
`run.bat diagnose target Ninja`.

### Specialty stores (beauty, home improvement, pet, club)

| Store | How products are found | Reviews | Notes |
|---|---|---|---|
| `sephora`, `sephora_ca` | Brand pages, from Sephora's brands list | The ones the product page loads (Bazaarvoice), plus "load more" | Also records each product's "loves" count (column `loves`), a popularity signal. Browser only. |
| `ulta` | Brand pages, from Ulta's brand sitemap | PowerReviews, loaded by the product page | Listing pages need no browser. |
| `homedepot` | Brand pages, from Home Depot's sitemaps (search is disallowed) | Loaded by the product page | Rate-limits hard, so it starts at a 45-second wait and runs slowly. |
| `costco` | Costco's own search (allowed) | Loaded by the product page | Costco.com has only part of the warehouse range; many prices are member-only. |
| `lowes`, `chewy` | Brand pages from their sitemaps | Loaded by the product page | Not field-tested: check with `run.bat diagnose lowes DeWalt` and `run.bat diagnose chewy Freshpet`. |

A brand with no brand page at a store simply has no products there.

### Brands' own Shopify stores (`shopify`)

Many brands sell on their own website, and many of those sites run on Shopify, which
publishes the whole catalog (every product's price, sale price and stock) at
`/products.json`, no browser needed. The stores are listed in `reference/shopify_stores.csv`
(ticker, brand as written in the watchlist, store URL, currency). 22 are listed: rhode,
Naturium, Kylie Cosmetics, Milk Makeup, Hero Cosmetics, Billie, Native, OWYN, Quest, Alani Nu,
Honest, Koss, Laird Superfood, Black Rifle Coffee, Zevia, FIGS, Solo Stove, Chubbies, HEYDUDE,
Hasbro Pulse, Mattel Creations and Vita Coco.

- Ratings and review counts come from each product page (plain HTTP). Only when the count
  grew is the page opened in the browser to read the new reviews its review app loads
  (Yotpo, Okendo, Stamped, Judge.me, Loox, Junip, ...).
- Not every listed site is on Shopify's standard storefront. Those that aren't are found
  on the first run, noted in the fetch log ("not a standard Shopify store") and skipped for
  30 days (`..\..\data\retail-scrapper\cache\shopify_status.json`). Their brands are still collected at the other
  stores.
- To add a store: add a row to `reference/shopify_stores.csv`, using a brand name that is in
  that company's `brands` in the watchlist.
- Each product also gets `oos_share`: the share of its sizes/colours that are sold out.

### Brands' own stores, not on Shopify (`brandsites`)

Big brands run their own stores on other platforms (nike.com, shop.lululemon.com, hoka.com,
gap.com, yeti.com, ...). These are listed in `reference/brand_sites.csv` (148 sites for 102
companies). What these pages show:

- price, sale price and stock for every size/colour, a star rating and a review count, and
  the reviews themselves. No site shows units sold: the sales signals are review-count
  growth, price cuts, and `oos_share` (the share of sizes/colours sold out, which climbs as
  a product sells through).

How it reads them:

- Product pages come from the site's sitemaps (the `sitemap` column, else robots.txt, else
  /sitemap.xml); only the product sitemaps when the site names them. Addresses must match
  `product_pattern` (a regular expression; empty = a broad default that fits most stores).
  The list is cached for 7 days in `..\..\data\retail-scrapper\cache\brandsite_<site>.json`.
- Each page's schema.org data (JSON-LD) gives price, rating, review count and, for a page
  with many variants, the lowest/highest price and `oos_share`. Plain HTTP first.
- When the review count grew, the page is opened in the browser and the reviews its review
  service loads are kept (Bazaarvoice, PowerReviews, Yotpo, Okendo, ...). A page never read
  before goes straight to the browser (one request instead of a plain read plus a browser read).
- Sites are read side by side: `collection.site_workers` (8) sites at a time, each paced on its
  own, and the weekly sitemap refresh downloads 8 sites at a time too. The same applies to the
  Shopify stores.
- Big sites have 10,000+ product pages, so each run reads up to
  `collection.brand_site_pages_per_run` (1500) per site, never-read pages first, then the
  ones read longest ago. A full pass of nike.com takes several daily runs.
- Not field-tested yet. Check a site with `run.bat diagnose brandsites HOKA`: it shows how
  many product pages the sitemaps gave and what one page yielded. If a site finds 0 pages,
  put its product sitemap in `sitemap` or a `product_pattern` in its row. Sites protected
  by bot-defense services may refuse the reads; they show as blocked in the fetch log, and
  the brand is still collected at the other stores.

### Best Buy (US and Canada)

- **Best Buy US** (`bestbuy`) uses Best Buy's free official developer API, so nothing is
  scraped and it is fast. Get a key at developer.bestbuy.com and put it in `.env` as
  `BESTBUY_API_KEY=...`. Without a key the store is simply skipped. It gives every product's
  price, sale price, rating, review count, availability and UPC, plus every review.
- **Best Buy Canada** (`bestbuy_ca`) has no public API. It reads the JSON feeds the
  bestbuy.ca website itself loads, falling back to the rendered page. Those feeds are
  undocumented, so check them once with `run.bat diagnose bestbuy_ca Logitech`.

### Per-store speed (adaptive)

The wait between requests adjusts itself per store, the way Scrapy's AutoThrottle does,
with a learned floor on top so each store settles at its own natural rate:

- It starts at the store's `store_delays` value (or `delay_seconds`, 6).
- Each clean response shortens it by 7%, down to `min_delay_seconds` (0.5 for every
  site; `store_min_delays` is empty by default so no store has its own floor). Robots.txt
  `Crawl-delay` is NOT enforced by default — the adaptive logic + learned floor set the
  pace. Set `respect_crawl_delay: true` to bring back Crawl-delay as a hard floor.
- A block, 429, 503 or timeout doubles it (up to `max_delay_seconds`, 90), and a
  `Retry-After` from the store is always respected.
- **Learned floor**: after a block, 115% of the delay that was active becomes a soft
  floor per site, so the wait settles just slower than the rate that got blocked
  (blocked at 2.0 s -> 2.3 s). A block at that floor raises it another 15%, so each store
  climbs to a rate it tolerates. Later blocks in the same bad stretch don't raise it, and
  it wears off (1% per page) after 100 clean pages in a row, to re-test the limit.
- Three blocks in a row pause that store for 10 minutes; the other stores carry on.

Set `adaptive_delay: false` to use the fixed `store_delays` instead. Best Buy US is an
official API and runs at 0.5 seconds.

Product pages at Canadian Tire and Shoppers are tried with plain HTTP first (no browser) and
opened in the browser only when their data isn't in the plain page. Walmart and Target
product details are read with plain HTTP too; the browser is used where a page only fills
in its data with JavaScript (Target listings and reviews, store search pages).

### What gets collected

| | Amazon | Walmart | Target | Canadian Tire | Shoppers |
|---|---|---|---|---|---|
| Price, list price, stock | yes | yes | yes | yes | yes |
| Rating and review count | yes | yes | yes | yes | yes |
| UPC (for cross-store matching) | sometimes | yes | yes | yes | yes |
| Best Sellers Rank, "bought in past month" | yes | | | | |
| Reviews | ~10 as a guest; full newest-first list if signed in | review pages | review feed | Bazaarvoice feed | Bazaarvoice feed |

Brand-owned stores (`shopify`, `brandsites`) also give `oos_share`, the share of a
product's sizes/colours that are sold out.

Amazon shows guests only a handful of reviews per product. For the full newest-first
review list, sign in once (optional, see below). For history before late 2023, the free
Amazon Reviews 2023 academic dataset (McAuley Lab, UCSD) can be loaded separately.

### Amazon sign-in (optional)

```bat
run.bat amazon-login        :: amazon.com      (run.bat amazon-login ca  for amazon.ca)
```

A visible Firefox window opens using the scraper's own browser profile. Sign in yourself,
tick "Keep me signed in", and close the window. The tool never asks for, stores or types
your password; Amazon's session cookies simply stay in that profile, as in any browser.
Scheduled runs then read review pages through it.

- Use a separate Amazon account, not the one you shop with. Automated reading while signed
  in is against Amazon's Conditions of Use, and Amazon can suspend accounts it flags.
- Sessions last weeks to months. When one ends, the monthly report says so at the top;
  run `run.bat amazon-login` again.
- Don't run it while a scheduled collection is running (they share the browser profile).

### Signals in the report

- **Abnormal tone**: this period's average review tone minus the average of the previous
  four periods (VADER sentiment, -1 to +1). Drops are the signal; research (Jin 2023,
  18.8M Amazon reviews, 292 firms) found falling tone predicted weaker sales and earnings surprises.
- **Abnormal rating** and **abnormal % of 1-2 star reviews**, same idea.
- **Complaint themes**: how often negative reviews mention breakage, defects, quality,
  returns, sizing, and so on, this period vs last.
- **Shelf metrics**: price changes, share on discount, share in stock, new ratings since the
  last run (a rough proxy for units sold) and Amazon sales-rank changes.

## Personal details

Your SEC contact name and email live in `.env` (`SEC_CONTACT_NAME`, `SEC_CONTACT_EMAIL`),
which is excluded from git. `.env.example` shows the format. SEC asks for a real contact
email; if it rejects a placeholder address, put a real one in `.env`.

## Resource use

Measured and estimated for one collection run:

| | Typical |
|---|---|
| Memory while collecting | ~150 MB Python + one headless Firefox, ~300-450 MB plus ~50-150 MB per open tab (up to `browser_tabs`, default 5); images, video and fonts blocked |
| Memory while writing the report | ~800 MB peak with 300,000 reviews in the window (measured) |
| CPU | Low: five stores in parallel, each waiting 6+ seconds between its own requests |
| Disk | ~25 MB per 300,000 reviews (measured); a few GB a year at most |
| Network | Roughly 1 MB per page; a weekly watchlist run is a few GB |
| Time | First run: listings for all ~200 watchlist brands in the first hours, then the review backfill for the rest of `max_hours` (10). The backfill takes roughly 3-5 days of running for Amazon (rough estimate); setting `collect_every_days: 1` until the queues in `..\..\data\retail-scrapper\cache\pending_*.json` are empty gets there in about a week. After that, weekly runs are mostly listing pages plus products with new reviews |

### Making it faster

Stores already run at the same time (`parallel_stores: true`), each at its own polite pace,
so a run takes about as long as the slowest store. Further levers, roughly in order of
how much they help versus what they cost:

- `collect_every_days: 1` during the first backfill: the queue is worked through every
  night instead of weekly. Put it back to 7 once `..\..\data\retail-scrapper\cache\pending_*.json` are empty.
- `history_days` is 365 (one year). Lowering it further shortens the first backfill but
  leaves the report with a thinner baseline.
- `max_products_per_brand` / `max_review_pages`: caps per brand and per product. Both are
  0 (no limit) because sampling biases the averages; use them only if time is critical.
- Drop a store from `retailers` that has little of your companies' products (often Shoppers).
- `min_delay_seconds` is 0.5 by default; lower it (e.g. 0.1) if the adaptive wait is
  bottoming out at the floor without triggering blocks. It still backs off on blocks and
  settles at the learned floor per site. Robots.txt Crawl-delays apply only when
  `respect_crawl_delay: true`.
- `universe.mode: watchlist` or `consumer`: far fewer companies than `all`.

## Browser and the "scrapping" profile

Pages are fetched with plain HTTP first (Best Buy US uses its official API instead).
If a store blocks that, the page is retried in a headless browser.

**Engine** (`collection.engine`): default is **Camoufox**, a patched Firefox with
anti-detection hardening (fingerprint, canvas/WebGL noise, matched navigator properties,
no `navigator.webdriver` leak). If Camoufox fails to launch for any reason, the fetcher
falls back automatically to Playwright's bundled Firefox or Chromium (`collection.browser`).
`collection.humanize: true` adds human-like cursor movement before interactions (slightly
slower, harder to detect). Set `engine: firefox` or `engine: chromium` to use Playwright
directly without Camoufox.

One window with one tab per worker is reused for the whole run, and images, video and
fonts are blocked to keep memory low.

The browser uses one dedicated profile, **`scrapping`** (`collection.browser_profile`),
stored in `data\profiles\scrapping`. It holds the scraper's cookies and the optional
Amazon sign-in, and both collection and `amazon-login` use only that profile. Camoufox
and Playwright Firefox are both Firefox-based and share this profile; Chromium gets
`scrapping-chromium`.

Camoufox is installed by `setup.bat` (via `python -m camoufox fetch`) into its own
folder; Playwright's bundled Firefox is installed under `%LOCALAPPDATA%\ms-playwright`.
Both are separate programs from the Firefox you browse with. Your installed Firefox's
profiles, bookmarks, logins and `profiles.ini` are never read or changed, and the
`scrapping` profile won't appear in your Firefox's profile list.

## Commands

```bat
run.bat all                                          :: universe + screening + collection + report
run.bat scheduled                                    :: what the nightly task runs
run.bat universe                                     :: just rebuild the company list
run.bat collect --retailers amazon,walmart --tickers CRSR,HBB
run.bat report                                       :: re-process saved data, rewrite the report
run.bat diagnose walmart "Hamilton Beach"           :: test one store
run.bat prices                                       :: update daily stock prices (chart-data/)
run.bat prices --check                               :: test the Alpaca keys
run.bat prices --tickers HBB,SN --full               :: download these tickers' whole history again
run.bat prices --overnight                           :: longer 1-minute backfill (6 h time box)
run.bat prices --no-minute                           :: daily prices only
schedule.bat prices                                  :: nightly 00:30 price task until the backfill is done
python -m pytest                                     :: tests (after .venv\Scripts\activate.bat)
```

## When a store stops working

Retailers change their pages and bot defenses often. Signs: a low success rate in the
report's coverage table, or `diagnose` finding 0 listings. Pages that looked blocked are
saved in `..\..\data\retail-scrapper\debug\`; send one to Claude to update that store's parser.

Tips: the fetch log shows "robots.txt disallows" for pages a store asked not to be read
(not an error to fix) and "pausing" when the adaptive wait backed off; set `headless: false`
to watch the browser and clear a one-time challenge by hand.

## Files

```
config.yaml                 settings
reference\watchlist.csv     companies with Amazon at 10%+ of revenue (collected first)
reference\brand_overrides.csv   real brands for auto-found companies
reference\sedar_companies.csv   your SEDAR+ export
data\profiles\scrapping\    the scraper's own Firefox profile (stays in the project)
logs\                       one log per scheduled run (60 kept)
```

Everything collected goes to the shared data folder, next to the other data-collection tools
(`DATA_DIR` / `REPORTS_DIR` in `.env` can move it):

```
<repo>\data\retail-scrapper\
  raw\          collected snapshots (Parquet)
  cache\        company lists, screening results, product lists, robots.txt copies,
                brand-page lists, pending_<store>.json (pages queued)
  debug\        pages that failed, for troubleshooting
  chart-data\   stock prices: daily\, bars_1min\, corporate_actions.parquet
  reports\
    latest.md   the newest report (monthly or on-demand)
    monthly\    one report per month, with its metrics_<month>.csv
    on-demand\  reports from run.bat report, with metrics_<date>.csv
    signals\    signal_panel.csv (run.bat signals)
    edge\       edge_<date>.md and edge_quarters.csv (run.bat edge)
```

## Notes

- Scraping retail sites can breach their terms of service even for public pages. This
  tool reads only public pages at a slow pace and never signs in or buys anything; how
  you use it is your call.
- Review tone is one input, not a trading signal on its own.
- Storage stays small: tens of GB a year at most.

## History, monthly signals and the stock comparison

| Command | What it does |
|---|---|
| `run.bat backfill [--months 24] [--top 10] [--tickers HBB] [--retailers amazon] [--max-hours 8]` | Reads the Wayback Machine's dated copies of each brand's most-reviewed product pages and stores them as past snapshots (rating count, price, Amazon "bought in past month", sales rank). Run it after the first `collect`. Resumable. |
| `run.bat signals` | Writes `signals\signal_panel.csv` (shared reports folder): one row per company per month (ratings added, reviews written, Amazon units floor, review stars and tone, price and discount moves, each with a same-product year-over-year figure where a year of history exists). |
| `run.bat edge` | Writes `edge\edge_<date>.md` and `edge\edge_quarters.csv` (shared reports folder): each signal against reported revenue growth (SEC data) and against the next 1 and 3 months of stock return in excess of the benchmark. Needs `yfinance` (installed by `setup.bat`). |
| `run.bat compact` | Merges each month's many small data files into one, so reports stay fast. Safe to run any time no collection is running. |

The monthly report ends with the same monthly table, and its shelf table compares each
product with its own previous snapshot (new ratings are also shown per day).

Settings in `config.yaml`: `store_history_days` (three years of reviews on the first read
at stores with fast review feeds), `detail_min_new` / `detail_max_wait_days` (batch Amazon
product re-reads), `report.velocity_exclude`, `report.benchmark`, and `backfill`.

How to read the signals, and their limits, are at the top of `retail_scrapper/signals.py`
and in the "Read this first" section of every edge report.

### Speed settings

- `detail_coverage: 0.9` reads product pages only for the products holding 90% of a brand's
  ratings at a store, most-reviewed first; every product still gets its listing snapshot.
  Set it to `1.0` to read every page.
- `reviews_via_feed: true` reads reviews from the store's review feed without opening the
  product page (Sephora, Ulta, Target and any other Bazaarvoice/PowerReviews store).
- Product pages are queued by how many new ratings they carry, so a run with `max_hours`
  set spends its time on the pages that matter most.
- `report.retailer_tickers` counts everything collected at a store toward the retailer's own
  ticker (ULTA, BBY, CHWY, TGT, WMT, HD, LOW, COST, AMZN) in `signals` and `edge`.
- `store_lanes: 2` reads two companies' listing pages, and two product pages, at once per
  store; `site_workers: 8` does the same for brand sites and Shopify stores. Each website's
  own pacing still applies across all lanes, so a site is never asked faster than it allows:
  one page downloads while the next waits its turn.

## Live status line

In a console window, `run.bat collect` (and `all`) clears the screen and keeps one winget-style
line updated in place; everything else goes to `logs\collect_<date>_<time>.log`:

    3:12:00 / ~1:44:01 left  - ███████████████████▒▒▒▒▒▒▒▒▒▒▒  65%  │  Companies 131/131 listed  │  SN SharkNinja: stores 10/10, pages 87/206  │  2 errors

- The bar and percentage estimate the whole run: time so far / (time so far + time left).
  Time left counts each store's remaining listing pages, its queued product pages, and the
  product pages the remaining companies will probably add, each at that store's measured
  speed (remembered in `..\..\data\retail-scrapper\cache\run_speeds.json` for the next run's first estimate).
  Stores run side by side, so the slowest one sets the time left.
- Companies: listed at every store while listing pages are read, then finished everywhere.
- Then the company being worked on now: at how many stores it's listed, and its product
  pages read out of those queued for it.
- The spinner and clock keep moving four times a second, even while a page loads.

Scheduled runs write to a log file instead, so the line is off there.

## Stock prices for backtesting

`run.bat prices` keeps a permanent daily price history (from 2016, `prices.start` in config.yaml)
for every watchlist company, inactive ones included so backtests aren't skewed by survivorship,
plus the benchmarks (`prices.benchmarks`) and the retailers' own tickers. `all` and the daily
`scheduled` task run it too; after the first download a run takes seconds.

- **US listings** come from Alpaca's free market-data API. Put a free key in `.env`
  (`ALPACA_API_KEY`, `ALPACA_SECRET_KEY`; sign up at alpaca.markets, paper account is enough). The
  key is only used to read prices. Alpaca follows renames (Victoria's Secret is under VSXY) and keeps
  delisted symbols' history.
- **TSX, TSX Venture and OTC listings**, and everything if no keys are set, come from Yahoo Finance.

Stored in `chart-data/daily/<TICKER>.parquet`, one row per trading day:

| column | meaning |
|---|---|
| `open high low close volume` | as traded that day (raw) |
| `close_split volume_split` | adjusted for splits only |
| `close_adj` | adjusted for splits, dividends and spin-offs: use this for returns |
| `trades vwap` | trade count and volume-weighted price (Alpaca only) |
| `source currency` | alpaca / yahoo; USD / CAD |

`chart-data/corporate_actions.parquet` holds splits, dividends, mergers, name changes and
delistings. When a new split or dividend appears, that ticker's whole history is downloaded again
so the adjusted prices stay consistent; otherwise only the last 10 days are re-read, and every
ticker is fully refreshed every 30 days (`prices.full_refresh_days`).

In DuckDB (`storage.connect()`): `price_daily`, `price_returns` (daily total return per ticker) and
`corporate_actions`, alongside the scraped tables, e.g.

```sql
SELECT r.ticker, date_trunc('month', CAST(r.date AS DATE)) AS month, exp(sum(ln(1 + r.ret))) - 1 AS ret
FROM price_returns r GROUP BY ALL
```

### 1-minute bars

Same design and settings as the gov-contracts-scrapper: every trading day from 2019-01-02
(`prices.bars_start`), 04:00 to 20:00 Eastern including pre- and after-market, raw (unadjusted)
prices, for every US-listed ticker (204 today: Alpaca has no minute data for TSX/OTC here).

- **Order:** each run tops up the current month for every ticker first, then fills history one
  month at a time going backwards, every ticker getting a month before the next older one, so
  recent data is complete first. Delisted or renamed symbols are retried under their old name.
- **Time box:** 60 minutes inside `all` and the daily task (`prices.max_minutes`), 6 hours with
  `--overnight` (`schedule.bat prices` registers that as a nightly 00:30 task). The first full
  download is about 2 to 4 hours of requests at the free limit (180 a minute), so with the
  overnight task it is done after the first night; without it, after a few days. It always
  resumes where it stopped. Only one price update runs at a time.
- **Size:** about 16 bytes per bar (prices stored as whole numbers of 1/10,000 dollar, times as
  UTC nanoseconds, zstd). Roughly 2–3 GB for the whole history, growing ~300 MB a year.
  Everything under `chart-data` is capped by `prices.max_disk_gb` (200); at the cap, minute
  downloads stop and the report says so in bold.
- **Files:** `chart-data/bars_1min/<TICKER>/<YEAR>.parquet` (columns `t` ns UTC, `o h l c vw` in
  1/10,000 dollar, `v` shares, `n` trades). New downloads land in `bars_1min/_runs` and are merged
  into the yearly files at the end of each run (also `run.bat compact`).
- **Reading:** DuckDB view `price_bars_1min` already converts to dollars and Eastern time
  (`ts_et`), and `prices.minute("HBB", "2026-11-03")` gives a pandas frame. Minute prices are raw:
  across a split, use the daily `close_split / close` ratio to adjust them.

```sql
-- opening 30 minutes' move vs the previous close, per day
SELECT ticker, CAST(ts_et AS DATE) AS day, last(c ORDER BY t) AS close_0930_1000
FROM price_bars_1min WHERE strftime(ts_et, '%H:%M') BETWEEN '09:30' AND '09:59' GROUP BY ALL
```

The monthly report ends with a **Stock price data** section: tickers covered and from where,
tickers with no prices (survivorship gaps), how much of the minute history is in, bytes per bar,
and disk used against the cap.

`run.bat edge` reads its forward returns from this store, and only downloads from Yahoo what
the store doesn't have. About 2,500 rows per ticker for ten years: roughly 20–30 MB for all of them.

## Keeping reports or data on a USB drive

In `.env`:

```
REPORTS_DIR=E:\retail-reports
DATA_DIR=E:\retail-data
```

- `REPORTS_DIR`: reports (`latest.md`, `monthly\`, `on-demand\`, `signals\`, `edge\`) go there. If the drive isn't plugged in
  when a report is written, it goes to the shared reports folder
  (`<repo>\data\retail-scrapper\reports`) instead and the run prints
  a warning, so the scheduled task never fails over a missing USB.
- `DATA_DIR`: collected data and stock prices. Copy the contents of
  `<repo>\data\retail-scrapper` there first (except `reports`, which
  follows `REPORTS_DIR`). If that drive is missing,
  nothing runs and nothing is written elsewhere, so the history never splits across two places.
- A relative path (e.g. `REPORTS_DIR=..\shared-reports`) is taken from the project folder.

## Checking a run

- `run.bat health`: how the last collection went, store by store (pages fetched and refused,
  products and companies captured, product pages still queued), brand sites set aside, disk
  use and the stock price store. Run it after a collection instead of reading the logs.
- The overnight price task (`schedule.bat prices`) runs `run_prices.bat`, which keeps its
  output in `logs\prices_<time>.log` (the 30 newest).
