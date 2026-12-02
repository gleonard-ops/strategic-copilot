import re
import time
import random
import requests
from datetime import datetime
from urllib.parse import quote
import html as html_lib


def _strip_html(html: str) -> str:
    if not html:
        return ''
    text = re.sub(r'<[^>]+>', ' ', html)
    for entity, char in [('&nbsp;', ' '), ('&amp;', '&'), ('&lt;', '<'), ('&gt;', '>'), ('&quot;', '"')]:
        text = text.replace(entity, char)
    return re.sub(r'\s+', ' ', text).strip()[:8000]


def _get(url: str):
    try:
        resp = requests.get(url, timeout=30, headers={'User-Agent': 'Mozilla/5.0'})
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        print(f'    HTTP error fetching {url}: {e}')
        return None


def fetch_ashby(handle: str, company_name: str) -> list:
    # Some tenants (e.g. Blackpoint Cyber) use handles containing spaces or other
    # characters that aren't safe unescaped in a URL path. requests' internal
    # requote_uri happens to fix up simple cases like a bare space, but we
    # shouldn't depend on that — explicitly percent-encode the handle.
    safe_handle = quote(handle, safe='')
    data = _get(f'https://api.ashbyhq.com/posting-api/job-board/{safe_handle}?includeCompensation=true')
    if not data:
        return []
    jobs = []
    for item in data.get('jobs', []):
        loc = item.get('location') or {}
        jobs.append({
            'job_title':     item.get('title', ''),
            'company':       company_name,
            'job_url':       item.get('jobUrl', ''),
            'description':   (item.get('descriptionPlain') or _strip_html(item.get('descriptionHtml', '')))[:8000],
            'date_posted':   (item.get('publishedAt') or '')[:10],
            'location_raw':  loc.get('name', '') if isinstance(loc, dict) else str(loc),
        })
    return jobs


def fetch_greenhouse(handle: str, company_name: str) -> list:
    data = _get(f'https://boards-api.greenhouse.io/v1/boards/{handle}/jobs?content=true')
    if not data:
        return []
    jobs = []
    for item in data.get('jobs', []):
        loc = item.get('location') or {}
        jobs.append({
            'job_title':    item.get('title', ''),
            'company':      company_name,
            'job_url':      item.get('absolute_url', ''),
            'description':  _strip_html(item.get('content', ''))[:8000],
            'date_posted':  (item.get('updated_at') or '')[:10],
            'location_raw': loc.get('name', '') if isinstance(loc, dict) else str(loc),
        })
    return jobs


def fetch_lever(handle: str, company_name: str) -> list:
    # Most Lever accounts are on the global host, but some (e.g. Quantinuum)
    # are EU-hosted and only answer on api.eu.lever.co — the global host
    # returns nothing for those, not an error, so fall back automatically
    # rather than requiring a separate ATS type or sheet convention per region.
    data = _get(f'https://api.lever.co/v0/postings/{handle}?mode=json')
    if not isinstance(data, list) or not data:
        data = _get(f'https://api.eu.lever.co/v0/postings/{handle}?mode=json')
    if not isinstance(data, list):
        return []
    jobs = []
    for item in data:
        created_ms = item.get('createdAt', 0) or 0
        date_posted = datetime.utcfromtimestamp(created_ms / 1000).strftime('%Y-%m-%d') if created_ms else ''
        cats = item.get('categories') or {}
        jobs.append({
            'job_title':    item.get('text', ''),
            'company':      company_name,
            'job_url':      item.get('hostedUrl', ''),
            'description':  _strip_html(item.get('descriptionPlain') or item.get('description', ''))[:8000],
            'date_posted':  date_posted,
            'location_raw': cats.get('location', '') if isinstance(cats, dict) else '',
        })
    return jobs


def fetch_gem(handle: str, company_name: str) -> list:
    data = _get(f'https://api.gem.com/job_board/v0/{handle}/job_posts/')
    if not isinstance(data, list):
        return []
    jobs = []
    for item in data:
        loc = item.get('location') or {}
        jobs.append({
            'job_title':    item.get('title', ''),
            'company':      company_name,
            'job_url':      item.get('absolute_url', ''),
            'description':  (item.get('content_plain') or _strip_html(item.get('content', '')))[:8000],
            'date_posted':  (item.get('first_published_at') or '')[:10],
            'location_raw': loc.get('name', '') if isinstance(loc, dict) else str(loc),
        })
    return jobs

# ---------------------------------------------------------------------------
# WORKDAY PATCH v5  (replaces v4)
# `import random` must already be at the top of the fetchers file.
# In fetchers.py, select everything from the line `FETCH_ERRORS = []` down to
# the last line of fetch_workday (the `return jobs` just above
# `def fetch_careerpuck`), delete it, and paste this block in its place.
# Click at the very start of an empty line before pasting so no extra spaces
# get added in front of the first line.
# New in v5: when Workday blocks several boards in a row, wait and retry
# instead of giving up for the rest of the run.
# ---------------------------------------------------------------------------

FETCH_ERRORS = []

_WD_MIN_GAP = 1.5
_WD_COMPANY_GAP = 4.0
_WD_MAX_RETRIES = 4
_WD_BUDGET_SECONDS = 45 * 60
_WD_BREAKER_LIMIT = 4         # consecutive boards failing on page 1 -> cool down
_WD_COOLDOWN_SECONDS = 240    # how long to wait before probing again
_WD_MAX_COOLDOWNS = 3         # per run
_WD_DETAIL_FAIL_LIMIT = 3

# Stop paging once two full pages in a row are all "Posted 30+ Days Ago".
_WD_STOP_AT_30_PLUS = True

_wd_last_call = 0.0
_wd_start = None
_wd_consecutive_failures = 0
_wd_cooldowns_used = 0


def _wd_over_budget() -> bool:
    global _wd_start
    if _wd_start is None:
        _wd_start = time.time()
    return time.time() - _wd_start > _WD_BUDGET_SECONDS


def _wd_throttle(extra: float = 0.0):
    global _wd_last_call
    gap = _WD_MIN_GAP + extra + random.uniform(0, 1.0)
    wait = gap - (time.time() - _wd_last_call)
    if wait > 0:
        time.sleep(wait)
    _wd_last_call = time.time()


def _wd_request(session, method: str, url: str, **kwargs):
    resp = None
    for attempt in range(_WD_MAX_RETRIES):
        if _wd_over_budget():
            raise RuntimeError('Workday time budget exhausted')
        _wd_throttle()
        resp = session.request(method, url, timeout=30, **kwargs)
        if resp.status_code in (429, 500, 502, 503, 504):
            try:
                wait = float(resp.headers.get('Retry-After', ''))
            except ValueError:
                wait = min(5 * 2 ** attempt, 45)
            wait = min(wait, 60) + random.uniform(0, 2)
            print(f'    Workday {resp.status_code} (attempt {attempt + 1}/{_WD_MAX_RETRIES}), waiting {wait:.0f}s')
            time.sleep(wait)
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError(f'gave up after {_WD_MAX_RETRIES} attempts (last status {resp.status_code})')


def fetch_workday(handle: str, company_name: str, seniority_keywords: list = None,
                  seen_urls: set = None, prefilter=None) -> list:
    global _wd_consecutive_failures, _wd_cooldowns_used

    if '/' not in handle:
        print(f'    Workday handle must be "subdomain.wdN/board", got: {handle}')
        FETCH_ERRORS.append(f'{company_name}: bad Workday handle "{handle}"')
        return []

    if _wd_over_budget():
        print(f'    Skipping {company_name}: Workday time budget used up')
        FETCH_ERRORS.append(f'{company_name}: skipped (Workday time budget used up)')
        return []

    # Breaker: after several boards in a row fail on page 1, wait and probe
    # again (a few times per run) before giving up on the rest.
    if _wd_consecutive_failures >= _WD_BREAKER_LIMIT:
        remaining = _WD_BUDGET_SECONDS - (time.time() - (_wd_start or time.time()))
        if _wd_cooldowns_used < _WD_MAX_COOLDOWNS and remaining > _WD_COOLDOWN_SECONDS + 120:
            _wd_cooldowns_used += 1
            print(f'    Workday is blocking this runner; cooling down {_WD_COOLDOWN_SECONDS}s '
                  f'(cooldown {_wd_cooldowns_used}/{_WD_MAX_COOLDOWNS})')
            time.sleep(_WD_COOLDOWN_SECONDS)
            # One more failure after the cooldown trips the breaker again.
            _wd_consecutive_failures = _WD_BREAKER_LIMIT - 1
        else:
            print(f'    Skipping {company_name}: Workday appears to be blocking this runner')
            FETCH_ERRORS.append(f'{company_name}: skipped (circuit breaker open)')
            return []

    tenant_domain, board = handle.split('/', 1)
    company_slug = tenant_domain.split('.')[0]
    base = f'https://{tenant_domain}.myworkdayjobs.com'
    api = f'{base}/wday/cxs/{company_slug}/{board}'

    _default = ['VP', 'Director', 'Head of', 'Vice President', 'Senior Director']
    terms = [t.lower() for t in (seniority_keywords or _default)]

    session = requests.Session()
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/124.0 Safari/537.36',
        'Accept': 'application/json',
        'Accept-Language': 'en-US,en;q=0.9',
        'Origin': base,
        'Referer': f'{base}/en-US/{board}',
    })

    _wd_throttle(extra=_WD_COMPANY_GAP)
    try:
        session.get(f'{base}/en-US/{board}', timeout=30,
                    headers={'Accept': 'text/html,application/xhtml+xml'})
    except Exception:
        pass

    listings = []
    offset, limit = 0, 20
    first_total = None
    failed = False
    permanent_error = False
    stopped_early = False
    old_pages_in_row = 0

    while True:
        try:
            resp = _wd_request(
                session, 'POST', f'{api}/jobs',
                json={'limit': limit, 'offset': offset, 'searchText': '', 'appliedFacets': {}},
                headers={'Content-Type': 'application/json'},
            )
            data = resp.json()
            except Exception as e:
            print(f'    Workday listing error for {company_name}: {e}')
            failed = True
            break

        batch = data.get('jobPostings', [])
        if not batch:
            break
        listings.extend(batch)
        if first_total is None:
            first_total = data.get('total', 0) or 0

        if _WD_STOP_AT_30_PLUS:
            page_all_old = all('30+' in (p.get('postedOn') or '') for p in batch)
            old_pages_in_row = old_pages_in_row + 1 if page_all_old else 0
            if old_pages_in_row >= 2:
                stopped_early = True
                break

        offset += limit
        if offset >= first_total or offset >= 2000:
            break

    note = ' (stopped early: reached postings older than 30 days)' if stopped_early else ''
    print(f'    Workday scanned {len(listings)} of {first_total or 0} postings{note}')

    if failed and not listings:
        if not permanent_error:
            _wd_consecutive_failures += 1
        FETCH_ERRORS.append(f'{company_name}: Workday listing failed on first page')
        return []
    if failed:
        FETCH_ERRORS.append(f'{company_name}: Workday listing PARTIAL ({len(listings)} of {first_total or 0})')
    _wd_consecutive_failures = 0

    if prefilter is not None:
        seniority_matches = list(listings)
    else:
        seniority_matches = [
            p for p in listings
            if any(term in (p.get('title') or '').lower() for term in terms)
        ]

    candidates = []
    already_seen = 0
    prefiltered_out = 0
    for posting in seniority_matches:
        ext_path = posting.get('externalPath', '')
        if not ext_path:
            continue
        job_url = f'{base}/en-US/{board}{ext_path}'
        if seen_urls and job_url in seen_urls:
            already_seen += 1
            continue
        if prefilter is not None:
            stub = {
                'job_title':    posting.get('title', ''),
                'company':      company_name,
                'job_url':      job_url,
                'description':  '',
                'date_posted':  '',
                'location_raw': posting.get('locationsText', ''),
            }
            if not prefilter(stub):
                prefiltered_out += 1
                continue
        candidates.append((posting, ext_path, job_url))

    print(f'    Postings checked: {len(seniority_matches)} | already seen: {already_seen} | '
          f'failed title filter: {prefiltered_out} | fetching details for: {len(candidates)}')

    jobs = []
    detail_failures = 0
    skipped = 0
    for i, (posting, ext_path, job_url) in enumerate(candidates):
        if detail_failures >= _WD_DETAIL_FAIL_LIMIT:
            skipped += len(candidates) - i
            break
        try:
            detail_resp = _wd_request(session, 'GET', f'{api}{ext_path}')
            info = detail_resp.json().get('jobPostingInfo', {})
            detail_failures = 0
        except Exception:
            detail_failures += 1
            skipped += 1
            continue

        jobs.append({
            'job_title':    info.get('title') or posting.get('title', ''),
            'company':      company_name,
            'job_url':      job_url,
            'description':  _strip_html(info.get('jobDescription', ''))[:8000],
            'date_posted':  (info.get('startDate') or '')[:10],
            'location_raw': posting.get('locationsText', ''),
        })

    if skipped:
        print(f'    {skipped} postings skipped (description fetch failed); they will retry next run')
        FETCH_ERRORS.append(f'{company_name}: {skipped} postings skipped (detail fetch failed)')

    return jobs
                      
def fetch_careerpuck(handle: str, company_name: str) -> list:
    url = f'https://api.careerpuck.com/v1/public/job-boards/{handle}'
    try:
        resp = requests.get(
            url,
            headers={
                'User-Agent': 'Mozilla/5.0',
                'Accept': '*/*',
                'Origin': 'https://app.careerpuck.com',
                'Referer': 'https://app.careerpuck.com/',
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        print(f'    CareerPuck error fetching {url}: {e}')
        return []

    postings = data.get('jobs', [])
    if not postings:
        return []

    jobs = []
    for item in postings:
        # content is double HTML-entity-encoded, e.g. &amp;apos; -> &apos; -> '
        raw_content = item.get('content', '') or ''
        decoded = html_lib.unescape(html_lib.unescape(raw_content))

        loc = item.get('location') or item.get('office') or ''
        if isinstance(loc, dict):
            loc = loc.get('name', '') or loc.get('city', '') or ''

        jobs.append({
            'job_title':    item.get('title', ''),
            'company':      company_name,
            'job_url':      item.get('publicUrl') or item.get('applyUrl', ''),
            'description':  _strip_html(decoded)[:8000],
            'date_posted':  (item.get('postedAt') or '')[:10],
            'location_raw': str(loc),
        })

    return jobs


FETCHERS = {
    'ashby':      fetch_ashby,
    'greenhouse': fetch_greenhouse,
    'lever':      fetch_lever,
    'gem':        fetch_gem,
    'workday':    fetch_workday,
    'careerpuck': fetch_careerpuck,
}
