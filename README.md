# AppGallery Scraper

Scrapes a list of Huawei AppGallery app pages with headless Chromium
(Playwright) and produces a clean JSON database of app metadata:
`name`, `icon`, `brief`, `screenshots`, and `sourceUrl`. Runs locally or
fully automated through GitHub Actions.

## Project structure

```
.
├── .github/
│   └── workflows/
│       └── scrape.yml        # CI workflow: scrape + commit results
├── data/
│   ├── appgallery_data.json  # INPUT: list of {"id", "url"} entries
│   └── output.json           # OUTPUT: scraped app database
├── logs/
│   └── errors.json           # Apps that failed after 3 retries
├── scripts/
│   ├── scrape.py             # The scraper itself
│   └── requirements.txt
└── README.md
```

## Input format (`data/appgallery_data.json`)

```json
[
  { "id": "cube_shooting_merge", "url": "https://appgallery.huawei.com/app/C123456789" }
]
```

`data/appgallery_data.json` in this repo has already been populated from
the app/game list you provided (49 entries).

## Output format (`data/output.json`)

```json
[
  {
    "id": "cube_shooting_merge",
    "name": "Cube Shooting Merge",
    "icon": "https://...",
    "brief": "Merge cubes and defeat enemies...",
    "screenshots": [
      "https://...",
      "https://...",
      "https://..."
    ],
    "sourceUrl": "https://appgallery.huawei.com/app/C123456789"
  }
]
```

Every record is guaranteed to have between 3 and 8 unique screenshot URLs;
apps for which that can't be satisfied (or that fail to load 3 times in a
row) are skipped from `output.json` and recorded in `logs/errors.json`
instead, so a handful of problem pages never blocks the whole run.

## Running locally

```bash
cd scripts
pip install -r requirements.txt
python -m playwright install --with-deps chromium

python scrape.py \
  --input ../data/appgallery_data.json \
  --output ../data/output.json \
  --errors ../logs/errors.json \
  --proxies ../proxies.json   # optional, skipped automatically if the file is absent
```

## Running in GitHub Actions

The workflow at `.github/workflows/scrape.yml` runs:

- **Manually** — from the Actions tab, click "Run workflow"
  (`workflow_dispatch`).
- **Automatically** — whenever `data/appgallery_data.json` is pushed to
  `main`.

Each run installs Python 3.12, Playwright + Chromium, executes the
scraper, and — if the output changed — commits `data/output.json` and
`logs/errors.json` back to the repository as the `github-actions[bot]`
user. Results are also uploaded as a downloadable workflow artifact.

## Optional proxy support

If you want every request routed through a proxy (useful if AppGallery
starts rate-limiting the GitHub-hosted runner IPs):

1. In your repo, go to **Settings → Secrets and variables → Actions**.
2. Add a new secret named **`PROXIES_JSON`** containing a JSON array like:

   ```json
   [
     { "proxy": "socks5://1.2.3.4:1080" },
     { "proxy": "socks5://5.6.7.8:1080" }
   ]
   ```

3. That's it — the workflow writes the secret to a local `proxies.json`
   file before running the scraper, the scraper picks one entry at
   random for the browser launch, and the file is deleted again before
   anything is committed.

If the secret is not set, the workflow (and the script, when run
locally without `--proxies`) simply skips proxy configuration and
connects directly. A sample proxy list in the same shape is included at
the repo root as `proxies.json.example` for local testing — copy it to
`proxies.json` if you want to try the proxy path locally (do **not**
commit real, working proxies to a public repo).

## Notes on extraction resilience

AppGallery's markup can change without notice, so each field is pulled
using a small fallback chain rather than one fixed selector:

- **name**: `og:title` meta tag → `<title>` → heading selectors
- **icon**: `og:image` meta tag → app-icon selectors
- **brief**: `og:description` / `<meta name="description">` → description selectors
- **screenshots**: gallery/carousel image selectors, deduplicated and
  capped to 3–8 URLs

If AppGallery's layout changes significantly, the selector lists near
the top of `scripts/scrape.py` (`extract_name`, `extract_icon`,
`extract_brief`, `extract_screenshots`) are the only things that should
need updating.

## Retry & error handling

- Each app gets up to **3 attempts** with exponential backoff between
  retries.
- A failure on one app never stops the batch — it's recorded in
  `logs/errors.json` with the id, URL, attempt count, error message, and
  a timestamp, and the scraper moves on.
- Up to 4 apps are scraped concurrently (`MAX_CONCURRENCY` in
  `scrape.py`) to keep total run time reasonable without hammering the
  target site.
