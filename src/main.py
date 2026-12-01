import os
import sys
from datetime import datetime, timezone

from sheets import get_client, ensure_setup, read_seen_urls, append_scored_urls, append_results, load_companies, load_profile
from fetchers import FETCHERS, FETCH_ERRORS
from filters import passes_title_filter, is_too_old
from scorer import score_jobs


def _is_workday(company):
    return str(company.get('ATS Type', '')).strip().lower() == 'workday'


def _order_companies(companies):
    """Run every non-Workday board first, then the Workday boards, rotated by a
    different amount each day so boards that run out of time get priority on a
    later day instead of being skipped every day."""
    workday = [c for c in companies if _is_workday(c)]
    others = [c for c in companies if not _is_workday(c)]
    if workday:
        shift = (datetime.now(timezone.utc).toordinal() * 12) % len(workday)
        workday = workday[shift:] + workday[:shift]
    return others + workday


def main():
    print(f'[{datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")} UTC] Strategic Copilot starting')

    api_key   = os.environ.get('ANTHROPIC_API_KEY', '').strip()
    sheets_id = os.environ.get('GOOGLE_SHEETS_ID', '').strip()

    if not api_key or not sheets_id:
        print('ERROR: ANTHROPIC_API_KEY and GOOGLE_SHEETS_ID must be set')
        sys.exit(1)

    # SCAN_MODE: 'all' (default), 'no_workday', or 'workday_only'
    scan_mode = os.environ.get('SCAN_MODE', 'all').strip().lower() or 'all'
    if scan_mode not in ('all', 'no_workday', 'workday_only'):
        print(f'ERROR: unknown SCAN_MODE "{scan_mode}" (use all, no_workday or workday_only)')
        sys.exit(1)

    client = get_client()

    print('Checking Google Sheet setup...')
    ensure_setup(client, sheets_id)

    print('Loading config from Google Sheets...')
    companies = _order_companies(load_companies(client, sheets_id))
    if scan_mode == 'no_workday':
        companies = [c for c in companies if not _is_workday(c)]
    elif scan_mode == 'workday_only':
        companies = [c for c in companies if _is_workday(c)]
    profile   = load_profile(client, sheets_id)
    seen_urls = read_seen_urls(client, sheets_id)

    print(f'  Scan mode: {scan_mode}')
    print(f'  {len(companies)} active companies')
    print(f'  {len(seen_urls)} URLs in dedup cache')

    threshold  = int(profile.get('score_threshold', 6) or 6)
    new_urls   = []
    qualifying = []
    total_fetched  = 0
    total_filtered = 0
    total_new      = 0
    total_scored   = 0

    for company in companies:
        name   = str(company.get('Company Name', '')).strip()
        ats    = str(company.get('ATS Type', '')).strip().lower()
        handle = str(company.get('ATS Handle', '')).strip()

        if not name or not ats or not handle:
            print(f'  Skipping incomplete row: {company}')
            continue

        fetch_fn = FETCHERS.get(ats)
        if not fetch_fn:
            print(f'  Unknown ATS "{ats}" for {name} — skipping')
            continue

        # Per-company seniority override (e.g. Palantir uses 'lead' not 'director')
        from filters import _parse_list
        co_seniority_raw = str(company.get('Seniority Override', '')).strip()
        co_profile = dict(profile)
        if co_seniority_raw:
            co_profile['seniority_keywords'] = co_seniority_raw

        print(f'\n{name} ({ats}/{handle})')
        if ats == 'workday':
            seniority = _parse_list(co_profile.get('seniority_keywords', ''))

            # Title/location pre-check run on the Workday listing, before the
            # per-job description request. Fails OPEN: if the filter errors on
            # a description-less stub, the job is kept rather than dropped.
            def prefilter(stub, _p=co_profile):
                try:
                    return passes_title_filter(stub, _p)
                except Exception:
                    return True

            jobs = fetch_fn(handle, name, seniority_keywords=seniority or None,
                            seen_urls=seen_urls, prefilter=prefilter)
        else:
            jobs = fetch_fn(handle, name)
        total_fetched += len(jobs)
        print(f'  Fetched:   {len(jobs)}')

        filtered = [j for j in jobs if not is_too_old(j) and passes_title_filter(j, co_profile)]
        total_filtered += len(filtered)
        print(f'  Filtered:  {len(filtered)}')

        new_jobs = [j for j in filtered if j.get('job_url') and j['job_url'] not in seen_urls]
        total_new += len(new_jobs)
        print(f'  New:       {len(new_jobs)}')

        if not new_jobs:
            continue

        print(f'  Scoring {len(new_jobs)} jobs...')
        scored = score_jobs(new_jobs, profile, api_key)
        total_scored += len(scored)

        for s in scored:
            url = s.get('Job URL', '')
            if url and url not in seen_urls:
                new_urls.append((url, s.get('Fit Score', '')))
                seen_urls.add(url)

        hits = [s for s in scored if s.get('Fit Score', 0) >= threshold and len(s) > 2]
        qualifying.extend(hits)
        print(f'  Score >= {threshold}: {len(hits)}')

    print(f'\n{"="*40}')
    print(f'Total fetched:   {total_fetched}')
    print(f'After filters:   {total_filtered}')
    print(f'New (unscored):  {total_new}')
    print(f'Scored:          {total_scored}')
    print(f'Qualifying:      {len(qualifying)}')
    print(f'Fetch problems:  {len(FETCH_ERRORS)}')
    print(f'{"="*40}')

    if FETCH_ERRORS:
        print('\nCompanies with fetch problems:')
        for err in FETCH_ERRORS:
            print(f'  - {err}')

    print('\nWriting to Google Sheets...')
    if new_urls:
        append_scored_urls(client, sheets_id, new_urls)
        print(f'  Wrote {len(new_urls)} URLs to Scored URLs tab')
    if qualifying:
        append_results(client, sheets_id, qualifying)
        print(f'  Wrote {len(qualifying)} jobs to Opportunities CRM tab')

    print(f'\n[{datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")} UTC] Done')

    # Fail the run (after the Sheet is saved) when many Workday boards had problems,
    # so a degraded run shows red in Actions instead of looking healthy.
    # Raise the 8 if you'd rather only see red when things are really broken.
    if sum('Workday' in e for e in FETCH_ERRORS) > 8:
        sys.exit(1)


if __name__ == '__main__':
    main()
