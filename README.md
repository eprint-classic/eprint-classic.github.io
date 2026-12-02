# IACR ePrint Mirror

This repo is not monitored. Please email the maintainer for any PR/comment.

## How the listing is updated

Once a day, the `ci` workflow (`.github/workflows/daily_update.yml`) runs
`code/get.py` and then `code/run.sh`, which turns `data.txt` into the pages.
`code/get.py` follows the rules IACR sets for automated access to
eprint.iacr.org, and reads them again on every run:

- It identifies itself as
  `eprint-classic/2.0 (+https://github.com/eprint-classic/eprint-classic.github.io)`.
- It fetches https://eprint.iacr.org/robots.txt first and obeys the rules
  for the `eprint-classic` user-agent (or `*`), including `Crawl-delay`.
- It reads metadata through the OAI-PMH endpoint (https://eprint.iacr.org/oai)
  and asks only for records changed since the previous run, which
  `harvest.json` records. It waits at least 5 seconds between requests.
- It never retries a refusal (HTTP 401/403, a redirect, or a robots.txt
  disallow). The workflow then switches its own schedule off.

To stop this harvester, a robots.txt group is enough:

    User-agent: eprint-classic
    Disallow: /oai

### After a refusal

The schedule stays off until the maintainer has sorted the problem out
with IACR (eprint-abuse at iacr.org) and runs
`gh workflow enable daily_update.yml -R eprint-classic/eprint-classic.github.io`.
To harvest every record again, delete `harvest.json`.
