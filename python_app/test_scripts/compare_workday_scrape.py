import os
import sys
import re
import json
import time
import argparse
import requests
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed

# Ensure python_app directory is in sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.append(BASE_DIR)

from scrape_ats_helper import (
    get_db_connection,
    get_board_by_company,
    is_intern_title,
    is_tech_title,
    is_usa_location,
    is_valid_job
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Content-Type": "application/json"
}

INTERN_FACET_REGEX = re.compile(
    r'\b(intern|interns|internship|co[\s-]?op|coop|student\s*workers?|student\s*programs?|student|apprentice|early[\s-]?career)\b',
    re.IGNORECASE
)
EXCLUDE_FACET_REGEX = re.compile(r'\b(internal|international)\b', re.IGNORECASE)

TARGET_FACET_PARAMS = {
    "workersubtype",
    "jobfamily",
    "jobfamilygroup",
    "jobfamilygrouphierarchy",
    "job_profiles",
    "jobcategory",
    "job_type",
    "employment_type",
    "workertype"
}


def get_all_workday_companies():
    """Retrieves all companies from company_ats table with ats = 'workday'."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT company, workday_url FROM company_ats WHERE LOWER(ats) = 'workday' ORDER BY company"
        )
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        return [{"company": r[0], "workday_url": r[1]} for r in rows]
    except Exception as e:
        print(f"Error fetching workday companies from DB: {e}")
        return []


def _post_with_retry(session, url, payload, max_retries=5):
    """Executes POST request with backoff retry on HTTP 429."""
    for attempt in range(max_retries):
        try:
            resp = session.post(url, json=payload, headers=HEADERS, timeout=15)
            if resp.status_code == 200:
                return resp.json()
            elif resp.status_code == 429:
                wait_time = int(resp.headers.get("Retry-After", 2 ** attempt))
                time.sleep(wait_time)
            else:
                break
        except Exception:
            time.sleep(1)
    return None


def discover_intern_facets(facets_data):
    """
    Dynamically inspects the facets returned in the initial Workday response
    and extracts matching IDs for intern/student/co-op categories.
    """
    applied_facets = {}
    applied_details = []

    for facet in facets_data:
        param = facet.get("facetParameter", "")
        param_lower = param.lower()

        # Check if the facet parameter is relevant for job/worker categorization
        if param_lower in TARGET_FACET_PARAMS or "subtype" in param_lower or "family" in param_lower or "type" in param_lower:
            matching_ids = []
            for val in facet.get("values", []):
                descriptor = val.get("descriptor", "")
                val_id = val.get("id")
                count = val.get("count", 0)

                if INTERN_FACET_REGEX.search(descriptor) and not EXCLUDE_FACET_REGEX.search(descriptor):
                    if val_id:
                        matching_ids.append(val_id)
                        applied_details.append(f"{param}: '{descriptor}' (count={count})")

            if matching_ids:
                applied_facets[param] = matching_ids

    return applied_facets, applied_details


def scrape_full_scan(company, base_api_url, session):
    """
    Method 1: Full scan without facets.
    Paginates through ALL postings with offset, then filters with is_valid_job.
    """
    start_time = time.time()
    query_url = f"{base_api_url.rstrip('/')}/jobs"
    limit = 20
    request_count = 0

    initial_payload = {
        "appliedFacets": {},
        "limit": limit,
        "offset": 0,
        "searchText": ""
    }

    request_count += 1
    data = _post_with_retry(session, query_url, initial_payload) or {}
    total_jobs = data.get("total", 0)
    job_postings = list(data.get("jobPostings", []))

    offsets = list(range(limit, total_jobs, limit))
    if offsets:
        def fetch_offset(off):
            payload = {
                "appliedFacets": {},
                "limit": limit,
                "offset": off,
                "searchText": ""
            }
            res = _post_with_retry(session, query_url, payload)
            return res.get("jobPostings", []) if res else []

        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [executor.submit(fetch_offset, off) for off in offsets]
            for future in as_completed(futures):
                request_count += 1
                job_postings.extend(future.result())

    # Apply filtering: is_intern_title + is_tech_title + is_usa_location (is_valid_job)
    matched_jobs = {}
    for job in job_postings:
        title = job.get("title", "")
        locations_text = job.get("locationsText", "")
        ext_path = job.get("externalPath", "")
        job_id = ext_path.split("/")[-1] if ext_path else title

        if is_valid_job(title, locations_text):
            matched_jobs[job_id] = {
                "title": title,
                "locations": locations_text,
                "externalPath": ext_path
            }

    duration = round(time.time() - start_time, 2)
    return {
        "total_jobs_in_workday": total_jobs,
        "total_fetched": len(job_postings),
        "request_count": request_count,
        "matched_jobs": matched_jobs,
        "duration_sec": duration,
        "initial_data": data
    }


def scrape_dynamic_facet_scan(company, base_api_url, session, initial_data=None):
    """
    Method 2: Dynamic Facet Scan.
    1. Inspects facets from initial request (or performs initial request if not provided).
    2. If intern/student facets exist, applies them to narrow down pagination.
    3. If no matching facets exist, falls back to full offset scan.
    """
    start_time = time.time()
    query_url = f"{base_api_url.rstrip('/')}/jobs"
    limit = 20
    request_count = 0

    if initial_data is None:
        initial_payload = {
            "appliedFacets": {},
            "limit": limit,
            "offset": 0,
            "searchText": ""
        }
        request_count += 1
        initial_data = _post_with_retry(session, query_url, initial_payload) or {}

    facets_list = initial_data.get("facets", [])
    applied_facets, applied_details = discover_intern_facets(facets_list)

    job_postings = []
    total_jobs = 0

    if applied_facets:
        # Query with discovered facets
        facet_payload = {
            "appliedFacets": applied_facets,
            "limit": limit,
            "offset": 0,
            "searchText": ""
        }
        request_count += 1
        data = _post_with_retry(session, query_url, facet_payload) or {}
        total_jobs = data.get("total", 0)
        job_postings = list(data.get("jobPostings", []))

        offsets = list(range(limit, total_jobs, limit))
        if offsets:
            def fetch_facet_offset(off):
                payload = {
                    "appliedFacets": applied_facets,
                    "limit": limit,
                    "offset": off,
                    "searchText": ""
                }
                res = _post_with_retry(session, query_url, payload)
                return res.get("jobPostings", []) if res else []

            workers = min(len(offsets), 5)
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = [executor.submit(fetch_facet_offset, off) for off in offsets]
                for future in as_completed(futures):
                    request_count += 1
                    job_postings.extend(future.result())
    else:
        # Fallback to standard offset scan when no intern facets exist
        total_jobs = initial_data.get("total", 0)
        job_postings = list(initial_data.get("jobPostings", []))

        offsets = list(range(limit, total_jobs, limit))
        if offsets:
            def fetch_offset(off):
                payload = {
                    "appliedFacets": {},
                    "limit": limit,
                    "offset": off,
                    "searchText": ""
                }
                res = _post_with_retry(session, query_url, payload)
                return res.get("jobPostings", []) if res else []

            with ThreadPoolExecutor(max_workers=5) as executor:
                futures = [executor.submit(fetch_offset, off) for off in offsets]
                for future in as_completed(futures):
                    request_count += 1
                    job_postings.extend(future.result())

    # Apply filtering: is_valid_job
    matched_jobs = {}
    for job in job_postings:
        title = job.get("title", "")
        locations_text = job.get("locationsText", "")
        ext_path = job.get("externalPath", "")
        job_id = ext_path.split("/")[-1] if ext_path else title

        if is_valid_job(title, locations_text):
            matched_jobs[job_id] = {
                "title": title,
                "locations": locations_text,
                "externalPath": ext_path
            }

    duration = round(time.time() - start_time, 2)
    return {
        "facets_applied": applied_details,
        "has_facets": bool(applied_facets),
        "total_jobs_in_scope": total_jobs,
        "total_fetched": len(job_postings),
        "request_count": request_count,
        "matched_jobs": matched_jobs,
        "duration_sec": duration
    }


def compare_company(company_entry, session):
    company = company_entry["company"]
    workday_url = company_entry.get("workday_url")

    _, base_api_url = get_board_by_company("workday", company)
    if not base_api_url:
        base_api_url = workday_url
    if not base_api_url:
        print(f"[-] {company}: No base API URL found. Skipping.")
        return None

    print(f"\n==================================================")
    print(f"Testing Company: {company}")
    print(f"API Base URL: {base_api_url}")
    print(f"--------------------------------------------------")

    # 1. Full Scan (Method 1)
    print(f"[*] Running Method 1: Full Scan (offset through all jobs + is_valid_job)...")
    res_full = scrape_full_scan(company, base_api_url, session)
    print(f"    -> Total Workday Jobs: {res_full['total_jobs_in_workday']}")
    print(f"    -> Requests: {res_full['request_count']}, Time: {res_full['duration_sec']}s")
    print(f"    -> Matched Valid Tech Intern Jobs: {len(res_full['matched_jobs'])}")

    # 2. Dynamic Facet Scan (Method 2)
    print(f"[*] Running Method 2: Dynamic Facet Scan...")
    res_facet = scrape_dynamic_facet_scan(company, base_api_url, session, initial_data=res_full.get("initial_data"))
    if res_facet["has_facets"]:
        print(f"    -> Discovered Facets: {res_facet['facets_applied']}")
    else:
        print(f"    -> No specific intern facets found. Fell back to full offset scan.")
    print(f"    -> Jobs In Scope: {res_facet['total_jobs_in_scope']} (Fetched: {res_facet['total_fetched']})")
    print(f"    -> Requests: {res_facet['request_count']}, Time: {res_facet['duration_sec']}s")
    print(f"    -> Matched Valid Tech Intern Jobs: {len(res_facet['matched_jobs'])}")

    # 3. Compare Results
    full_keys = set(res_full["matched_jobs"].keys())
    facet_keys = set(res_facet["matched_jobs"].keys())

    missing_in_facet = full_keys - facet_keys
    missing_in_full = facet_keys - full_keys
    is_identical = (full_keys == facet_keys)

    print(f"[+] Comparison Result: {'MATCH (Identical)' if is_identical else 'MISMATCH'}")
    if missing_in_facet:
        print(f"    [!] Jobs present in Full Scan but MISSING in Facet Scan ({len(missing_in_facet)}):")
        for k in missing_in_facet:
            job = res_full["matched_jobs"][k]
            print(f"        - {job['title']} | {job['locations']} ({job['externalPath']})")
    if missing_in_full:
        print(f"    [+] Extra jobs found in Facet Scan ({len(missing_in_full)}):")
        for k in missing_in_full:
            job = res_facet["matched_jobs"][k]
            print(f"        - {job['title']} | {job['locations']} ({job['externalPath']})")

    speedup = round(res_full["duration_sec"] / max(res_facet["duration_sec"], 0.01), 1)
    req_reduction = round((1 - (res_facet["request_count"] / max(res_full["request_count"], 1))) * 100, 1)
    print(f"    -> Speedup: {speedup}x faster | Request Reduction: {req_reduction}%")

    return {
        "company": company,
        "base_api_url": base_api_url,
        "is_identical": is_identical,
        "has_facets": res_facet["has_facets"],
        "facets_applied": res_facet["facets_applied"],
        "full_scan": {
            "total_jobs": res_full["total_jobs_in_workday"],
            "requests": res_full["request_count"],
            "time_sec": res_full["duration_sec"],
            "matched_count": len(full_keys),
            "matched_jobs": res_full["matched_jobs"]
        },
        "facet_scan": {
            "total_jobs_in_scope": res_facet["total_jobs_in_scope"],
            "requests": res_facet["request_count"],
            "time_sec": res_facet["duration_sec"],
            "matched_count": len(facet_keys),
            "matched_jobs": res_facet["matched_jobs"]
        },
        "missing_in_facet": [res_full["matched_jobs"][k] for k in missing_in_facet],
        "missing_in_full": [res_facet["matched_jobs"][k] for k in missing_in_full],
        "speedup": speedup,
        "request_reduction_pct": req_reduction
    }


def main():
    parser = argparse.ArgumentParser(description="Compare Workday full scan vs dynamic facet scan.")
    parser.add_argument("--company", type=str, default=None, help="Specific company name to test (optional).")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of companies to test.")
    parser.add_argument("--output", type=str, default="workday_comparison_report.json", help="Path to save JSON report.")
    args = parser.parse_args()

    session = requests.Session()

    companies = get_all_workday_companies()
    if not companies:
        print("No companies with ATS 'workday' found in DB.")
        return

    if args.company:
        companies = [c for c in companies if c["company"].lower() == args.company.lower()]
        if not companies:
            print(f"Company '{args.company}' not found among Workday companies.")
            return

    if args.limit:
        companies = companies[:args.limit]

    print(f"Found {len(companies)} Workday companies to compare.\n")

    results = []
    for c in companies:
        try:
            res = compare_company(c, session)
            if res:
                results.append(res)
        except Exception as e:
            print(f"Error testing company {c['company']}: {e}")

    # Final Summary Table
    print("\n" + "=" * 90)
    print("FINAL COMPARISON SUMMARY: FULL SCAN vs DYNAMIC FACET SCAN")
    print("=" * 90)
    header = f"{'Company':<22} | {'Full Match':<10} | {'Facet Match':<11} | {'Match?':<7} | {'Full Time':<10} | {'Facet Time':<10} | {'Speedup':<8} | {'Facets Used'}"
    print(header)
    print("-" * len(header))

    total_full_time = 0
    total_facet_time = 0
    total_missing = 0

    for r in results:
        company_name = r["company"][:21]
        full_cnt = r["full_scan"]["matched_count"]
        facet_cnt = r["facet_scan"]["matched_count"]
        match_str = "YES" if r["is_identical"] else "NO"
        full_time = f"{r['full_scan']['time_sec']}s"
        facet_time = f"{r['facet_scan']['time_sec']}s"
        sp = f"{r['speedup']}x"
        facets_summary = ", ".join(r["facets_applied"]) if r["has_facets"] else "None (Full scan fallback)"
        if len(facets_summary) > 35:
            facets_summary = facets_summary[:32] + "..."

        total_full_time += r["full_scan"]["time_sec"]
        total_facet_time += r["facet_scan"]["time_sec"]
        total_missing += len(r["missing_in_facet"])

        print(f"{company_name:<22} | {full_cnt:<10} | {facet_cnt:<11} | {match_str:<7} | {full_time:<10} | {facet_time:<10} | {sp:<8} | {facets_summary}")

    print("-" * len(header))
    overall_speedup = round(total_full_time / max(total_facet_time, 0.01), 1)
    print(f"TOTAL TIME: Full Scan = {round(total_full_time, 1)}s | Dynamic Facet Scan = {round(total_facet_time, 1)}s | Overall Speedup: {overall_speedup}x")
    print(f"TOTAL MISSING JOBS ACROSS ALL COMPANIES: {total_missing}")

    # Save to JSON
    report_path = os.path.join(BASE_DIR, args.output)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print(f"\nDetailed JSON report saved to: {report_path}")


if __name__ == "__main__":
    main()
