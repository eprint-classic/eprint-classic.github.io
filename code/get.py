"""Update data.txt with the papers changed on the IACR ePrint archive.

The harvester follows the rules IACR sets for automated access, and reads
them afresh on every run because they change:

* It names itself in the User-Agent (product token `eprint-classic`) and
  points to this repository.
* It fetches https://eprint.iacr.org/robots.txt first and obeys the rules
  for `eprint-classic` (or `*`) as RFC 9309 defines them: wildcards,
  longest match, Allow on a tie. A Crawl-delay there lengthens the pause
  between requests. If robots.txt fails with a server or network error,
  it fetches nothing else.
* It reads metadata through OAI-PMH, the interface IACR offers for it, and
  asks only for the records changed since the last successful run.
* It pauses between requests and retries only a 429/503 whose Retry-After
  says how long to wait.
* It never retries a refusal (401, 403, a redirect, a robots.txt
  disallow). It exits with status 2 and, under GitHub Actions, sets the
  step output `refused=true` so the workflow switches its schedule off.

State lives next to the pages: data.txt holds one line per paper, newest
first, and harvest.json the date the next harvest starts from. Without
harvest.json the harvester asks for every record.
"""

import gzip
import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urljoin, urlsplit

SITE = "https://eprint.iacr.org"
BOT = "eprint-classic"
USER_AGENT = BOT + "/2.0 (+https://github.com/eprint-classic/eprint-classic.github.io)"

DATA_FILE = "data.txt"
STATE_FILE = "harvest.json"

MIN_DELAY = 5.0         # seconds between requests; Crawl-delay can raise it
MAX_RETRY_AFTER = 600   # longest Retry-After worth waiting for in one run
MAX_RETRIES = 2         # per request, for 429/503 with Retry-After only
TIMEOUT = 60
OVERLAP_DAYS = 1        # ask again for the day before the last run started

PAPER_URL = "https://eprint.iacr.org/"
NS = {
    "oai": "http://www.openarchives.org/OAI/2.0/",
    "dc": "http://purl.org/dc/elements/1.1/",
}
LINE_KEY = re.compile(r'<li><a href="https://eprint\.iacr\.org/(\d+)/(\d+)"')


class Refused(Exception):
    """IACR declined; a person has to look before the harvester runs again."""


class Unavailable(Exception):
    """A server or network failure; the next scheduled run tries again."""


def log(message):
    print(message, flush=True)


# ---------------------------------------------------------------- HTTP


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # hand every 3xx back to the caller


_opener = urllib.request.build_opener(_NoRedirect)
_last_request = None


def fetch(url, delay):
    """One GET, sent at least `delay` seconds after the previous one.
    Redirects are not followed. Returns (status, headers, body)."""
    global _last_request
    if _last_request is not None:
        wait = _last_request + delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
    try:
        try:
            with _opener.open(request, timeout=TIMEOUT) as response:
                status, headers, body = response.status, response.headers, response.read()
        except urllib.error.HTTPError as err:
            status, headers, body = err.code, err.headers, err.read()
    except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
        raise Unavailable(f"GET {url}: {err}") from err
    finally:
        _last_request = time.monotonic()
    if headers.get("Content-Encoding", "").lower() == "gzip":
        body = gzip.decompress(body)
    return status, headers, body


def retry_after(headers):
    """Seconds the server asked us to wait, or None if it did not say."""
    value = (headers.get("Retry-After") or "").strip()
    if value.isdigit():
        return int(value)
    try:
        when = parsedate_to_datetime(value)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def get(url, delay):
    """Body of a 200. Refusals raise Refused at once; a 429/503 is retried
    only when Retry-After names a wait of at most MAX_RETRY_AFTER."""
    for attempt in range(MAX_RETRIES + 1):
        status, headers, body = fetch(url, delay)
        if status == 200:
            return body
        if 300 <= status < 400:
            raise Refused(f"{url} redirected to {headers.get('Location')}")
        if status in (401, 403):
            raise Refused(f"{url} returned HTTP {status}")
        if status in (429, 503) and attempt < MAX_RETRIES:
            wait = retry_after(headers)
            if wait is not None and wait <= MAX_RETRY_AFTER:
                log(f"HTTP {status}; waiting {wait:.0f}s as Retry-After asks")
                time.sleep(wait)
                continue
        raise Unavailable(f"{url} returned HTTP {status}")


# ---------------------------------------------------------- robots.txt


def load_rules():
    """Fetch robots.txt; return (rules, crawl_delay) that apply to BOT."""
    url = SITE + "/robots.txt"
    for _ in range(5):  # RFC 9309 asks crawlers to follow five redirects
        status, headers, body = fetch(url, MIN_DELAY)
        if not 300 <= status < 400:
            break
        target = urljoin(url, headers.get("Location", ""))
        if not urlsplit(target).path.endswith("/robots.txt"):
            raise Refused(f"robots.txt redirected to {target}")
        url = target
    else:
        raise Unavailable("robots.txt: too many redirects")
    if status == 200:
        return parse_robots(body.decode("utf-8", "replace").lstrip("﻿"), BOT)
    if status in (401, 403):
        raise Refused(f"robots.txt returned HTTP {status}")
    if 400 <= status < 500 and status != 429:
        return [], 0.0  # no robots.txt, no rules (RFC 9309 2.3.1.3)
    raise Unavailable(f"robots.txt returned HTTP {status}, so nothing may "
                      "be fetched (RFC 9309 2.3.1.4)")


def parse_robots(text, bot):
    """Rules and Crawl-delay of the groups naming `bot`, else of `*`."""
    groups, group = [], None
    for raw in text.splitlines():
        key, sep, value = raw.split("#", 1)[0].partition(":")
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if group is None or group["has_rules"]:
                group = {"agents": set(), "rules": [], "delay": None, "has_rules": False}
                groups.append(group)
            token = re.match(r"\*|[A-Za-z_-]+", value)
            if token:
                group["agents"].add(token.group(0).lower())
        elif group is None:
            continue
        elif key in ("allow", "disallow"):
            group["has_rules"] = True
            if value:
                group["rules"].append((key == "allow", value))
        elif key == "crawl-delay":
            try:
                group["delay"] = float(value)
            except ValueError:
                pass
    mine = ([g for g in groups if bot.lower() in g["agents"]]
            or [g for g in groups if "*" in g["agents"]])
    rules = [rule for g in mine for rule in g["rules"]]
    delays = [g["delay"] for g in mine if g["delay"] is not None]
    return rules, max(delays, default=0.0)


def allowed(rules, path):
    """The longest matching pattern decides; Allow wins a tie."""
    if path == "/robots.txt":
        return True
    best, verdict = -1, True
    for allow, pattern in rules:
        if len(pattern) < best or not _matches(pattern, path):
            continue
        if len(pattern) > best or allow:
            best, verdict = len(pattern), allow
    return verdict


def _matches(pattern, path):
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = ".*".join(re.escape(part) for part in body.split("*"))
    return (re.fullmatch if anchored else re.match)(regex, path) is not None


# ------------------------------------------------------------- OAI-PMH


def oai_page(url, rules, delay):
    parts = urlsplit(url)
    if not allowed(rules, f"{parts.path}?{parts.query}"):
        raise Refused(f"robots.txt does not allow {BOT} to fetch {url}")
    body = get(url, delay)
    try:
        root = ET.fromstring(body)
    except ET.ParseError as err:
        raise Unavailable(f"{url}: response is not XML ({err})") from err
    if root.tag != "{%s}OAI-PMH" % NS["oai"]:
        raise Unavailable(f"{url}: response is not OAI-PMH")
    return root


def harvest(rules, delay, since):
    """ListRecords changed on or after `since` (None: all of them).

    Returns (lines, deleted, response_date, complete): new data.txt lines
    by key, keys of deleted records, the server's date at the start, and
    whether every record the server announced arrived."""
    params = {"verb": "ListRecords", "metadataPrefix": "oai_dc"}
    if since:
        params["from"] = since
    lines, deleted = {}, set()
    response_date, announced, seen, skipped = None, None, 0, 0
    while True:
        root = oai_page(f"{SITE}/oai?{urlencode(params)}", rules, delay)
        response_date = response_date or root.findtext("oai:responseDate", None, NS)
        error = root.find("oai:error", NS)
        if error is not None:
            if error.get("code") == "noRecordsMatch":
                break
            raise Unavailable(f"OAI error {error.get('code')}: {(error.text or '').strip()}")
        listing = root.find("oai:ListRecords", NS)
        if listing is None:
            raise Unavailable("OAI response has neither ListRecords nor error")
        for record in listing.findall("oai:record", NS):
            seen += 1
            header = record.find("oai:header", NS)
            if header is not None and header.get("status") == "deleted":
                key = key_of(header.findtext("oai:identifier", "", NS).rsplit(":", 1)[-1])
                if key:
                    deleted.add(key)
                    lines.pop(key, None)
                continue
            item = render(record)
            if item is None:
                skipped += 1
                continue
            lines[item[0]] = item[1]
            deleted.discard(item[0])
        token = listing.find("oai:resumptionToken", NS)
        if token is not None and announced is None:
            size = token.get("completeListSize", "")
            announced = int(size) if size.isdigit() else None
        log(f"records received: {seen}" + (f" of {announced}" if announced else ""))
        if token is None or not (token.text or "").strip():
            break
        params = {"verb": "ListRecords", "resumptionToken": token.text.strip()}
    if skipped:
        log(f"skipped {skipped} records without an ePrint identifier")
    return lines, deleted, response_date, announced is None or seen >= announced


def key_of(year_slash_number):
    year, _, number = year_slash_number.partition("/")
    if year.isdigit() and number.isdigit():
        return int(year), int(number)
    return None


def render(record):
    """(key, data.txt line) of a live record, or None if it has no ePrint URL."""
    title = record.find(".//dc:title", NS)
    ident = record.find(".//dc:identifier", NS)
    if title is None or ident is None or ident.text is None:
        return None
    if not ident.text.startswith(PAPER_URL):
        return None
    parts = ident.text[len(PAPER_URL):].split("/")
    if len(parts) < 2:
        return None
    year, number = parts[0], parts[1]
    key = key_of(f"{year}/{number}")
    if key is None:
        return None
    authors = ", ".join(html.escape(a.text, quote=False)
                        for a in record.findall(".//dc:creator", NS) if a.text)
    line = (f'<li><a href="{PAPER_URL}{year}/{number}">{year}/{number}</a> '
            f'(<a href="{PAPER_URL}{year}/{number}.pdf">PDF</a>) '
            f'<dd><b>{html.escape(title.text or "", quote=False)}</b>'
            f'<dd><em>{authors}</em></li>')
    # one paper per line: code/parse.py reads data.txt line by line
    return key, line.replace("\r", " ").replace("\n", " ")


# ---------------------------------------------------------------- state


def load_papers():
    papers = {}
    if not os.path.exists(DATA_FILE):
        return papers
    with open(DATA_FILE, encoding="utf-8", newline="") as f:
        for line in f.read().split("\n"):
            if not line:
                continue
            match = LINE_KEY.match(line)
            if match is None:
                raise SystemExit(f"{DATA_FILE}: cannot read line {line[:80]!r}")
            papers[int(match.group(1)), int(match.group(2))] = line
    return papers


def write_atomically(path, text):
    with open(path + ".tmp", "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def set_output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def main():
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    since = state.get("from")
    if since and not os.path.exists(DATA_FILE):
        log(f"::error::{STATE_FILE} says to harvest from {since}, but {DATA_FILE} "
            f"is missing. Delete {STATE_FILE} to harvest every record.")
        return 1
    papers = load_papers()

    try:
        rules, crawl_delay = load_rules()
        delay = max(MIN_DELAY, crawl_delay)
        log(f"robots.txt: {len(rules)} rules apply to {BOT}; "
            f"{delay:g}s between requests")
        log(f"asking for records changed since {since or 'the beginning'}")
        lines, deleted, response_date, complete = harvest(rules, delay, since)
    except Refused as err:
        log(f"::error::eprint.iacr.org refused the harvester: {err}. "
            "Not retrying; see README.md before running it again.")
        set_output("refused", "true")
        return 2
    except Unavailable as err:
        log(f"::error::{err}. The next run asks again from {since or 'the beginning'}.")
        return 1

    added = sum(1 for key in lines if key not in papers)
    changed = sum(1 for key, line in lines.items() if key in papers and papers[key] != line)
    removed = sum(1 for key in deleted if key in papers)
    papers.update(lines)
    for key in deleted:
        papers.pop(key, None)
    write_atomically(DATA_FILE, "".join(papers[key] + "\n"
                                        for key in sorted(papers, reverse=True)))

    if complete and response_date:
        start = date.fromisoformat(response_date[:10]) - timedelta(days=OVERLAP_DAYS)
        state["from"] = start.isoformat()
        write_atomically(STATE_FILE, json.dumps(state, indent=2) + "\n")
    else:
        log(f"::warning::The server announced more records than arrived; "
            f"the next run asks again from {since or 'the beginning'}.")
    log(f"{added} new, {changed} changed, {removed} deleted; {len(papers)} papers; "
        f"next harvest from {state.get('from') or 'the beginning'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
