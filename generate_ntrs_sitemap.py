#!/usr/bin/env python3
"""
Generate comprehensive XML sitemaps for the NASA Technical Reports Server (NTRS).
Indexes:
  1. Historical Full-Text PDFs (1914-2009, ~218,000 URLs, modern era excluded to prevent duplicate Onyx ingestion)
  2. Modern Era Baseline PDFs (2010-Aug 2026, ~83,500 direct NASA-hosted PDF URLs, frozen)
  3. Active 2026 Updates (Sep 2026-Dec 2026, ~350+ direct NASA-hosted PDF URLs)
  4. Annual Sitemaps for Future Years (2027+)
  5. Complete Master Full-Text PDFs (~298,000 direct NASA-hosted PDF URLs)
  6. Metadata/Abstract Citations (~305,000 NTRS landing/abstract pages)
Outputs:
  - ntrs_sitemap.xml (Root Master Sitemap Index)
  - ntrs_pdf_sitemap.xml (Historical PDF Sitemap Index: chunks 1..11)
  - sitemaps/pdf/ntrs_pdf_1.xml ... 11.xml (20k URLs each, Historical 1914-2009)
  - sitemaps/pdf/ntrs_pdf_modern.xml (Modern PDFs 2010-Aug 2026, frozen)
  - sitemaps/pdf/ntrs_pdf_2026.xml (2026 Updates Sep-Dec 2026)
  - sitemaps/pdf/ntrs_pdf_{year}.xml (Annual Sitemaps for 2027+)
  - ntrs_pdf_all.xml (Flat Historical PDFs for Onyx Web Connector, modern excluded)
  - ntrs_pdf_complete.xml.gz (Flat Complete Full-Text PDFs 1914-present)
  - ntrs_citations_sitemap.xml (Citations Sitemap Index)
  - sitemaps/citations/ntrs_citations_1.xml ... 8.xml (Fixed chronological year shards, <=50k URLs each)
  - ntrs_citations_all.xml (Flat All Citations)
  - ntrs_all.xml.gz (Unified Flat All Records: All PDFs + Citations)
  - Plain-text URL lists (.txt)
"""

import io
import os
import re
import gzip
import time
import json
import datetime
from concurrent.futures import ThreadPoolExecutor
import requests

GITHUB_RAW_BASE = "https://raw.githubusercontent.com/Oht8wooWi8yait9n/ntrs/main"
NTRS_API_SEARCH = "https://ntrs.nasa.gov/api/citations/search"
NTRS_SITEMAP_INDEX = "https://ntrs.nasa.gov/sitemap.xml"
PDF_CHUNK_SIZE = 20000  # 20k URLs per sitemap (~24h embedding window in Onyx)
CITATIONS_CHUNK_SIZE = 50000
OFFICE_PDF_DERIVATIVE_RE = re.compile(r"\.(?:pptx?|docx?|xlsx?|rtf|odp|odt)\.pdf$", re.IGNORECASE)

# Fixed chronological year-prefix bounds for citation shards (each well under 50k URLs).
# Prevents cross-shard cascade diffs and false <lastmod> re-stamps when NASA adds new
# citations or withdraws historical records.
CITATION_SHARD_BOUNDS = [
    (0, 1970),      # Shard 1: <=1970 (~39.4k URLs)
    (1971, 1978),   # Shard 2: 1971-1978 (~44.5k URLs)
    (1979, 1984),   # Shard 3: 1979-1984 (~38.2k URLs)
    (1985, 1989),   # Shard 4: 1985-1989 (~38.6k URLs)
    (1990, 1994),   # Shard 5: 1990-1994 (~42.8k URLs)
    (1995, 2005),   # Shard 6: 1995-2005 (~42.8k URLs)
    (2006, 2019),   # Shard 7: 2006-2019 (~38.6k URLs)
    (2020, 9999),   # Shard 8: 2020+ (~21.4k URLs, ~28.6k headroom)
]


def write_deterministic_gzip(filepath, text_bytes):
    """Write gzip file with mtime=0 and only touch disk if compressed bytes changed."""
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0, compresslevel=6) as gz:
        gz.write(text_bytes)
    gz_bytes = buf.getvalue()
    if os.path.exists(filepath):
        try:
            with open(filepath, "rb") as f:
                if f.read() == gz_bytes:
                    return False
        except Exception:
            pass
    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    with open(filepath, "wb") as f:
        f.write(gz_bytes)
    return True


def load_url_set(filepath):
    """Load existing plain-text URL list into a set (empty set if missing)."""
    if not os.path.exists(filepath):
        return set()
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return {line.strip() for line in f if line.strip()}
    except Exception:
        return set()


def extract_lastmods_from_xml(filepath):
    """Extract {url: lastmod} mapping from an existing XML or XML.gz sitemap."""
    if not os.path.exists(filepath):
        return {}
    try:
        if filepath.endswith(".gz"):
            with gzip.open(filepath, "rt", encoding="utf-8") as f:
                content = f.read()
        else:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()
        return dict(re.findall(r'<loc>([^<]+)</loc>\s*<lastmod>([^<]+)</lastmod>', content))
    except Exception:
        return {}


def partition_citation_shards(citation_urls):
    """Assign citation URLs into fixed chronological year-prefix shards (no cross-shard cascade).
    If any bucket ever exceeds CITATIONS_CHUNK_SIZE (50,000), split it cleanly ascending."""
    buckets = [[] for _ in CITATION_SHARD_BOUNDS]
    for url in citation_urls:
        cid = url.rstrip("/").split("/")[-1]
        try:
            yr = int(cid[:4]) if len(cid) >= 4 else 0
        except ValueError:
            yr = 0
        placed = False
        for idx, (lo, hi) in enumerate(CITATION_SHARD_BOUNDS):
            if lo <= yr <= hi:
                buckets[idx].append(url)
                placed = True
                break
        if not placed:
            buckets[-1].append(url)

    shards = []
    for bucket in buckets:
        if not bucket:
            continue
        if len(bucket) <= CITATIONS_CHUNK_SIZE:
            shards.append(bucket)
        else:
            # Overflow safeguard: sort ascending so older 50k URLs freeze and newer ones spill forward
            asc = sorted(bucket)
            for i in range(0, len(asc), CITATIONS_CHUNK_SIZE):
                shards.append(asc[i:i + CITATIONS_CHUNK_SIZE])
    return shards

def get_iso_date():
    return datetime.date.today().isoformat()

def step1_fetch_all_citation_ids(base_dir=None):
    """Download official NTRS sitemaps and extract all citation IDs with retry and cache fallback."""
    print("=== Step 1: Downloading 116 official NTRS sitemaps ===")
    t0 = time.time()
    sitemap_urls = []
    try:
        resp = requests.get(NTRS_SITEMAP_INDEX, timeout=20)
        if resp.status_code == 200:
            sitemap_urls = re.findall(r'<loc>(https://ntrs\.nasa\.gov/sitemap-[^<]+)</loc>', resp.text)
    except Exception as e:
        print(f"  Warning: Could not fetch NTRS sitemap index: {e}")

    print(f"Found {len(sitemap_urls)} sub-sitemaps in official index.")

    def parse_sub(url):
        for attempt in range(5):
            try:
                r = requests.get(url, timeout=25)
                if r.status_code == 200:
                    text = gzip.decompress(r.content).decode("utf-8")
                    return re.findall(r'<loc>https://ntrs\.nasa\.gov/citations/(\d+)</loc>', text)
                elif r.status_code == 429:
                    time.sleep(2 * (attempt + 1))
            except Exception:
                time.sleep(1 + attempt)
        print(f"  [!] Failed to fetch {url} after 5 attempts.")
        return []

    all_ids = set()
    if sitemap_urls:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for ids in ex.map(parse_sub, sitemap_urls):
                all_ids.update(ids)

    # Cache fallback / safety check: If network issues dropped sitemaps, supplement from existing local files
    if base_dir and len(all_ids) < 550000:
        print(f"  [!] Warning: Harvested {len(all_ids):,} IDs (< 550k expected). Loading fallback IDs from local files...")
        cache_gz = os.path.join(base_dir, "ntrs_cache.json.gz")
        if os.path.exists(cache_gz):
            try:
                with gzip.open(cache_gz, "rt", encoding="utf-8") as f:
                    cdata = json.load(f)
                    all_ids.update(cdata.keys())
            except Exception:
                pass
        cit_txt = os.path.join(base_dir, "ntrs_citations_urls.txt")
        if os.path.exists(cit_txt):
            try:
                with open(cit_txt, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            cid = line.rstrip("/").split("/")[-1]
                            if cid.isdigit():
                                all_ids.add(cid)
            except Exception:
                pass
        print(f"  Restored total IDs to {len(all_ids):,} using local fallback cache.")

    dt = time.time() - t0
    print(f"Step 1 Complete: Extracted {len(all_ids):,} total unique citation IDs in {dt:.2f}s.\n")
    return all_ids

def resolve_download_url(pdf_url, orig_url):
    """For newly discovered double-extension Office-to-PDF derivatives (.pptx.pdf, .docx.pdf, etc.),
    probe via streamed GET (NASA STI's presigned S3 URLs reject HEAD with HTTP 403) and fall
    back to `links.original` when the converted PDF returns HTTP 404 NoSuchKey."""
    if not orig_url or orig_url == pdf_url or not OFFICE_PDF_DERIVATIVE_RE.search(pdf_url):
        return pdf_url
    try:
        with requests.get(pdf_url, allow_redirects=True, stream=True, timeout=15) as r:
            if r.status_code == 200:
                return pdf_url
            if r.status_code == 404:
                with requests.get(orig_url, allow_redirects=True, stream=True, timeout=15) as r_orig:
                    if r_orig.status_code == 200:
                        print(f"  [fallback] Broken STI Office PDF (404), using original: {orig_url}")
                        return orig_url
    except Exception as e:
        print(f"  [warn] Could not probe Office PDF derivative {pdf_url}: {e}")
    return pdf_url


def query_partition(item):
    name, body, year = item
    max_retries = 3
    for attempt in range(max_retries):
        try:
            r = requests.post(NTRS_API_SEARCH, json=body, timeout=45)
            if r.status_code == 200:
                results = r.json().get("results", [])
                extracted = []
                for doc in results:
                    cid = str(doc.get("id", ""))
                    downloads = doc.get("downloads", [])
                    for d in downloads:
                        links = d.get("links", {})
                        pdf_rel = links.get("pdf")
                        if pdf_rel and pdf_rel.endswith(".pdf"):
                            full_url = f"https://ntrs.nasa.gov{pdf_rel}"
                            orig_rel = links.get("original")
                            orig_url = f"https://ntrs.nasa.gov{orig_rel}" if orig_rel else ""
                            pub_dt = doc.get("published")
                            dis_dt = doc.get("distributionDate")
                            cre_dt = doc.get("created")
                            date_str = (pub_dt or dis_dt or cre_dt or f"{year}-01-01")[:10]
                            extracted.append((cid, full_url, orig_url, year, date_str))
                            break
                return extracted
            elif r.status_code == 429:
                time.sleep(2 * (attempt + 1))
        except Exception as e:
            if attempt == max_retries - 1:
                print(f"  Error querying {name}: {e}")
            time.sleep(1)
    return []

def ensure_dates_for_recent_years(pdf_dict, target_year=2026):
    """Ensure all cached records for target_year and beyond have accurate ISO date strings."""
    missing_cids = [
        cid for cid, v in pdf_dict.items()
        if v[1] >= target_year and len(v) < 3
    ]
    if not missing_cids:
        return 0
    print(f"Enriching {len(missing_cids):,} cached {target_year}+ records with precise publication dates...")
    date_map = {}
    for search_field in ["created", "published"]:
        body = {
            "page": {"size": 5000},
            "index": ["submissions*"],
            "disseminated": ["DOCUMENT_AND_METADATA"],
            search_field: {"gte": f"{target_year}-01-01T00:00:00", "lte": f"{target_year}-12-31T23:59:59"}
        }
        try:
            r = requests.post(NTRS_API_SEARCH, json=body, timeout=45)
            if r.status_code == 200:
                for doc in r.json().get("results", []):
                    cid = str(doc.get("id", ""))
                    pub_dt = doc.get("published")
                    dis_dt = doc.get("distributionDate")
                    cre_dt = doc.get("created")
                    dt = (pub_dt or dis_dt or cre_dt or f"{target_year}-01-01")[:10]
                    if cid not in date_map or dt > date_map[cid]:
                        date_map[cid] = dt
        except Exception as e:
            print(f"  Warning: Could not fetch {search_field} date map: {e}")

    for cid in missing_cids:
        val = pdf_dict[cid]
        yr = val[1]
        dt = date_map.get(cid, f"{yr}-01-01")
        pdf_dict[cid] = [val[0], yr, dt]
    print(f"Enrichment complete: {len(missing_cids):,} records updated with date strings.\n")
    return len(missing_cids)

def step2_harvest_full_text_pdfs(cache_file_gz=None, cache_file_json=None, force_refresh=False):
    """Load cached PDF links from gzip (or JSON) and incrementally harvest new PDFs for recent years."""
    pdf_dict = {}
    loaded = False

    # 1. Try loading from compressed gzip cache
    if cache_file_gz and os.path.exists(cache_file_gz) and not force_refresh:
        try:
            print(f"Loading cached PDF links from {cache_file_gz}...")
            with gzip.open(cache_file_gz, "rt", encoding="utf-8") as f:
                pdf_dict = json.load(f)
            print(f"Loaded {len(pdf_dict):,} cached PDF records from gzip cache.\n")
            loaded = True
        except Exception as e:
            print(f"Gzip cache load failed ({e}), checking uncompressed cache...")

    # 2. Try loading from uncompressed JSON cache if gzip not available
    if not loaded and cache_file_json and os.path.exists(cache_file_json) and not force_refresh:
        try:
            print(f"Loading cached PDF links from {cache_file_json}...")
            with open(cache_file_json, "r", encoding="utf-8") as f:
                pdf_dict = json.load(f)
            print(f"Loaded {len(pdf_dict):,} cached PDF records from JSON cache.\n")
            loaded = True
        except Exception as e:
            print(f"JSON cache load failed ({e}), harvesting fresh from API...")

    this_year = datetime.date.today().year

    # 3. If loaded, do an incremental check for recent years (current year and previous year)
    if loaded:
        print(f"=== Incremental Check: Checking NTRS API for new {this_year-1}..{this_year} publications ===")
        inc_tasks = []
        for y in range(this_year - 1, this_year + 1):
            inc_tasks.append((f"pub_{y}", {
                "page": {"size": 10000},
                "index": ["submissions*"],
                "disseminated": ["DOCUMENT_AND_METADATA"],
                "published": {"gte": f"{y}-01-01T00:00:00", "lte": f"{y}-12-31T23:59:59"}
            }, y))
            inc_tasks.append((f"cre_{y}", {
                "page": {"size": 10000},
                "index": ["submissions*"],
                "disseminated": ["DOCUMENT_AND_METADATA"],
                "created": {"gte": f"{y}-01-01T00:00:00", "lte": f"{y}-12-31T23:59:59"}
            }, y))

        new_count = 0
        updated_count = 0
        fallback_count = 0
        with ThreadPoolExecutor(max_workers=4) as ex:
            for batch in ex.map(query_partition, inc_tasks):
                for cid, pdf_url, orig_url, year, date_str in batch:
                    if cid not in pdf_dict:
                        resolved_url = resolve_download_url(pdf_url, orig_url)
                        if resolved_url != pdf_url:
                            fallback_count += 1
                        pdf_dict[cid] = [resolved_url, year, date_str]
                        new_count += 1
                    else:
                        entry = pdf_dict[cid]
                        if len(entry) < 3:
                            pdf_dict[cid] = [entry[0], entry[1], date_str]
                            updated_count += 1
                        elif date_str and entry[2] < date_str:
                            pdf_dict[cid] = [entry[0], entry[1], date_str]
                            updated_count += 1

        fb_note = f", {fallback_count:,} Office-PDF 404 fallbacks to original" if fallback_count else ""
        print(f"Incremental check complete: Added {new_count:,} new PDF records (enriched {updated_count:,} existing dates{fb_note}).")

        # Ensure all 2026+ records have accurate dates for partitioning
        enriched_count = ensure_dates_for_recent_years(pdf_dict, target_year=2026)

        if cache_file_gz and (new_count > 0 or updated_count > 0 or enriched_count > 0):
            try:
                payload = json.dumps(pdf_dict, sort_keys=True).encode("utf-8")
                write_deterministic_gzip(cache_file_gz, payload)
                print(f"Saved {len(pdf_dict):,} records to gzip cache {cache_file_gz}\n")
            except Exception as e:
                print(f"Warning: Could not save gzip cache: {e}\n")
        else:
            print("No new or updated PDF records; preserving existing gzip cache untouched.\n")

        return pdf_dict

    # 4. If not loaded, full harvest across 1914 to this_year + 1
    print("=== Step 2: Harvesting direct full-text PDF links from NTRS API ===")
    t0 = time.time()

    tasks = []
    # Published years 1914 to this_year + 1
    for y in range(1914, this_year + 2):
        body = {
            "page": {"size": 10000},
            "index": ["submissions*"],
            "disseminated": ["DOCUMENT_AND_METADATA"],
            "published": {"gte": f"{y}-01-01T00:00:00", "lte": f"{y}-12-31T23:59:59"}
        }
        tasks.append((f"pub_{y}", body, y))

    # Created years 2014 to this_year
    for y in range(2014, this_year + 1):
        body = {
            "page": {"size": 10000},
            "index": ["submissions*"],
            "disseminated": ["DOCUMENT_AND_METADATA"],
            "created": {"gte": f"{y}-01-01T00:00:00", "lte": f"{y}-12-31T23:59:59"}
        }
        tasks.append((f"cre_{y}", body, y))

    print(f"Dispatching {len(tasks)} partition queries with ThreadPoolExecutor...")

    with ThreadPoolExecutor(max_workers=8) as ex:
        for batch in ex.map(query_partition, tasks):
            for cid, pdf_url, orig_url, year, date_str in batch:
                if cid not in pdf_dict:
                    resolved_url = resolve_download_url(pdf_url, orig_url) if year >= 2026 else pdf_url
                    pdf_dict[cid] = [resolved_url, year, date_str]

    dt = time.time() - t0
    print(f"Step 2 Complete: Harvested {len(pdf_dict):,} citations with direct PDF links in {dt:.2f}s.\n")

    if cache_file_gz:
        try:
            payload = json.dumps(pdf_dict, sort_keys=True).encode("utf-8")
            write_deterministic_gzip(cache_file_gz, payload)
            print(f"Saved {len(pdf_dict):,} PDF links to gzip cache {cache_file_gz}\n")
        except Exception as e:
            print(f"Could not write gzip cache file: {e}\n")

    return pdf_dict

def write_urlset_xml(filepath, urls, lastmod, compress=False, fallback_lastmods=None):
    """Write standard urlset XML conforming to sitemaps.org (supports gzip compression).
    Preserves existing files without rewriting if the URL list has not changed, and merges
    any optional global fallback_lastmods (keeping the earliest recorded date per URL) so
    URLs never lose their original <lastmod> across shard boundaries."""
    actual_path = filepath if (filepath.endswith(".gz") or not compress) else filepath + ".gz"

    # Check if existing file has identical URLs to avoid bumping lastmod and polluting git diffs
    existing_lastmods = {}
    if os.path.exists(actual_path):
        try:
            if actual_path.endswith(".gz"):
                with gzip.open(actual_path, "rt", encoding="utf-8") as f:
                    content = f.read()
            else:
                with open(actual_path, "r", encoding="utf-8") as f:
                    content = f.read()
            existing_locs = re.findall(r'<loc>([^<]+)</loc>', content)
            if existing_locs == urls:
                return actual_path
            existing_lastmods = dict(re.findall(r'<loc>([^<]+)</loc>\s*<lastmod>([^<]+)</lastmod>', content))
        except Exception:
            pass

    merged_lastmods = dict(existing_lastmods)
    if fallback_lastmods:
        for u, dt in fallback_lastmods.items():
            if u not in merged_lastmods or dt < merged_lastmods[u]:
                merged_lastmods[u] = dt

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for u in urls:
        u_lastmod = merged_lastmods.get(u, lastmod)
        lines.append("  <url>")
        lines.append(f"    <loc>{u}</loc>")
        lines.append(f"    <lastmod>{u_lastmod}</lastmod>")
        lines.append("    <changefreq>monthly</changefreq>")
        lines.append("  </url>")
    lines.append("</urlset>")
    xml_bytes = ("\n".join(lines) + "\n").encode("utf-8")

    os.makedirs(os.path.dirname(actual_path) or ".", exist_ok=True)
    if compress or actual_path.endswith(".gz"):
        write_deterministic_gzip(actual_path, xml_bytes)
    else:
        with open(actual_path, "wb") as f:
            f.write(xml_bytes)
    return actual_path

def write_sitemapindex_xml(filepath, sub_sitemap_urls, lastmod):
    """Write standard sitemapindex XML referencing sub-sitemaps."""
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()
            existing_subs = re.findall(r'<loc>([^<]+)</loc>', content)
            if existing_subs == sub_sitemap_urls:
                return
        except Exception:
            pass

    os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        f.write('<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n')
        for s in sub_sitemap_urls:
            f.write("  <sitemap>\n")
            f.write(f"    <loc>{s}</loc>\n")
            f.write(f"    <lastmod>{lastmod}</lastmod>\n")
            f.write("  </sitemap>\n")
        f.write("</sitemapindex>\n")

def write_txt_list(filepath, urls):
    """Write plain text URL list, preserving existing file if content is identical."""
    content = "\n".join(urls) + "\n"
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                if f.read() == content:
                    return
        except Exception:
            pass
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)

def main():
    start_time = time.time()
    today = get_iso_date()
    base_dir = os.path.dirname(os.path.abspath(__file__))
    cache_file_gz = os.path.join(base_dir, "ntrs_cache.json.gz")
    cache_file_json = os.path.join(base_dir, "ntrs_cache.json")

    # 1. Fetch all citation IDs (with retry and local cache fallback)
    all_citation_ids = step1_fetch_all_citation_ids(base_dir=base_dir)

    # 2. Harvest all PDF URLs (uses local gzip cache if available, incrementally updates recent years)
    pdf_dict = step2_harvest_full_text_pdfs(cache_file_gz=cache_file_gz, cache_file_json=cache_file_json)

    # Ensure all harvested PDFs are included in citation IDs (since NASA's static sitemaps lag behind live API)
    all_citation_ids.update(pdf_dict.keys())

    # 3. Categorize URLs
    print("=== Step 3: Categorizing and partitioning URLs ===")
    all_pdf_urls = []
    modern_pdf_urls = []
    pdf_2026_urls = []
    future_year_urls = {}  # year -> list of urls
    historical_pdf_urls = []
    citation_urls = []

    # Load frozen baseline URL sets so previously frozen PDF sitemaps never churn when
    # NTRS backfills an older 2010-2026 report; newly discovered backfills flow into the
    # active annual update sitemap (ntrs_pdf_2026.xml, or ntrs_pdf_{current_year}.xml in 2027+).
    this_year = datetime.date.today().year
    frozen_modern_urls = load_url_set(os.path.join(base_dir, "ntrs_pdf_modern_urls.txt"))
    existing_2026_urls = load_url_set(os.path.join(base_dir, "ntrs_pdf_2026_urls.txt"))
    frozen_annual_urls = {}
    for past_y in range(2027, this_year):
        frozen_annual_urls[past_y] = load_url_set(os.path.join(base_dir, f"ntrs_pdf_{past_y}_urls.txt"))

    # Sort citations deterministically (newest first)
    sorted_all_ids = sorted(all_citation_ids, reverse=True)

    for cid in sorted_all_ids:
        if cid in pdf_dict:
            entry = pdf_dict[cid]
            pdf_url = entry[0]
            year = entry[1]
            date_str = entry[2] if len(entry) > 2 else f"{year}-01-01"
            all_pdf_urls.append(pdf_url)

            if year < 2010:
                historical_pdf_urls.append(pdf_url)
            elif frozen_modern_urls:
                # Honor frozen baselines first (zero churn on historical/modern/past-annual snapshots)
                if pdf_url in frozen_modern_urls:
                    modern_pdf_urls.append(pdf_url)
                elif pdf_url in existing_2026_urls:
                    pdf_2026_urls.append(pdf_url)
                else:
                    assigned_past = False
                    for past_y, url_set in frozen_annual_urls.items():
                        if pdf_url in url_set:
                            future_year_urls.setdefault(past_y, []).append(pdf_url)
                            assigned_past = True
                            break
                    if not assigned_past:
                        # Newly discovered 2010+ PDF -> route to the active annual update sitemap
                        target_y = max(year, this_year, 2026)
                        if target_y == 2026:
                            pdf_2026_urls.append(pdf_url)
                        else:
                            future_year_urls.setdefault(target_y, []).append(pdf_url)
            elif year > 2026:
                future_year_urls.setdefault(year, []).append(pdf_url)
            elif year == 2026:
                if date_str >= "2026-09-01":
                    pdf_2026_urls.append(pdf_url)
                else:
                    modern_pdf_urls.append(pdf_url)
            else:  # 2010 <= year < 2026
                modern_pdf_urls.append(pdf_url)
        else:
            citation_urls.append(f"https://ntrs.nasa.gov/citations/{cid}")

    print(f"Total Full-Text PDF URLs: {len(all_pdf_urls):,}")
    print(f"  Modern Era Baseline (2010-Aug 2026) PDFs: {len(modern_pdf_urls):,}")
    print(f"  Active 2026 Updates (Sep-Dec 2026) PDFs: {len(pdf_2026_urls):,}")
    for y in sorted(future_year_urls.keys()):
        print(f"  Annual {y} PDFs: {len(future_year_urls[y]):,}")
    print(f"  Historical (1914-2009) PDFs: {len(historical_pdf_urls):,}")
    print(f"Total Metadata/Abstract URLs: {len(citation_urls):,}")
    print(f"Combined Total URLs: {len(all_pdf_urls) + len(citation_urls):,}")

    # Safety Check: Prevent publishing corrupted or truncated sitemaps
    if len(all_pdf_urls) < 250000 or len(citation_urls) < 250000:
        raise RuntimeError(
            f"Safety check aborted: Found only {len(all_pdf_urls):,} PDFs and {len(citation_urls):,} citations "
            f"(expected ~297k PDFs and ~305k citations). Aborting to prevent sitemap corruption!"
        )

    # 4. Generate PDF Sitemaps (Historical chunks of 20k, modern excluded)
    print("\n=== Step 4: Generating PDF Sitemaps ===")
    pdf_sub_urls = []
    pdf_chunks = [historical_pdf_urls[i:i + PDF_CHUNK_SIZE] for i in range(0, len(historical_pdf_urls), PDF_CHUNK_SIZE)]
    for idx, chunk in enumerate(pdf_chunks, 1):
        rel_path = f"sitemaps/pdf/ntrs_pdf_{idx}.xml"
        file_path = os.path.join(base_dir, rel_path)
        write_urlset_xml(file_path, chunk, today)
        raw_url = f"{GITHUB_RAW_BASE}/{rel_path}"
        pdf_sub_urls.append(raw_url)
        print(f"  Wrote {rel_path} ({len(chunk):,} URLs)")

    # Clean up obsolete historical chunk files (e.g. ntrs_pdf_12.xml if it existed)
    chunk_idx = len(pdf_chunks) + 1
    while True:
        old_chunk = os.path.join(base_dir, f"sitemaps/pdf/ntrs_pdf_{chunk_idx}.xml")
        if os.path.exists(old_chunk):
            os.remove(old_chunk)
            print(f"  Removed obsolete {old_chunk}")
            chunk_idx += 1
        else:
            break

    # PDF Modern Sitemap (2010 - August 2026, frozen baseline)
    modern_rel = "sitemaps/pdf/ntrs_pdf_modern.xml"
    write_urlset_xml(os.path.join(base_dir, modern_rel), modern_pdf_urls, "2026-08-31")
    print(f"  Wrote {modern_rel} ({len(modern_pdf_urls):,} URLs - Frozen 2010-Aug 2026)")

    # PDF 2026 Sitemap (September 2026 - December 2026 updates)
    rel_2026 = "sitemaps/pdf/ntrs_pdf_2026.xml"
    write_urlset_xml(os.path.join(base_dir, rel_2026), pdf_2026_urls, today)
    print(f"  Wrote {rel_2026} ({len(pdf_2026_urls):,} URLs - Active Sep 2026-Dec 2026)")

    # Future Annual Sitemaps (2027+)
    future_subs = []
    for y in sorted(future_year_urls.keys()):
        rel_y = f"sitemaps/pdf/ntrs_pdf_{y}.xml"
        write_urlset_xml(os.path.join(base_dir, rel_y), future_year_urls[y], today)
        future_subs.append(f"{GITHUB_RAW_BASE}/{rel_y}")
        print(f"  Wrote {rel_y} ({len(future_year_urls[y]):,} URLs - Annual {y})")

    # PDF Sitemap Index (Historical chunks 1..11)
    write_sitemapindex_xml(os.path.join(base_dir, "ntrs_pdf_sitemap.xml"), pdf_sub_urls, today)
    print(f"  Wrote ntrs_pdf_sitemap.xml ({len(pdf_sub_urls)} sub-sitemaps)")

    # Unified Flat PDF Sitemap (Historical PDFs for Onyx Web Connector, modern/2026+ excluded, 37MB)
    write_urlset_xml(os.path.join(base_dir, "ntrs_pdf_all.xml"), historical_pdf_urls, today)
    print(f"  Wrote ntrs_pdf_all.xml ({len(historical_pdf_urls):,} URLs - Modern/2026+ excluded)")

    # Complete master of all PDFs (compressed .xml.gz to keep under GitHub 50MB limit)
    write_urlset_xml(os.path.join(base_dir, "ntrs_pdf_complete.xml.gz"), all_pdf_urls, today, compress=True)
    print(f"  Wrote ntrs_pdf_complete.xml.gz ({len(all_pdf_urls):,} URLs, compressed ~2.4MB)")

    # Remove obsolete uncompressed files exceeding GitHub's 50MB threshold
    for obsolete in ["ntrs_all.xml", "ntrs_pdf_complete.xml", "ntrs_pdf_historical.xml"]:
        old_p = os.path.join(base_dir, obsolete)
        if os.path.exists(old_p):
            os.remove(old_p)
            print(f"  Removed obsolete uncompressed file: {obsolete}")

    # 5. Generate Citations Sitemaps (Fixed chronological year-prefix shards, <=50k URLs each)
    print("\n=== Step 5: Generating Citations Sitemaps ===")
    global_cit_lastmods = extract_lastmods_from_xml(os.path.join(base_dir, "ntrs_citations_all.xml"))
    cit_sub_urls = []
    cit_chunks = partition_citation_shards(citation_urls)
    for idx, chunk in enumerate(cit_chunks, 1):
        rel_path = f"sitemaps/citations/ntrs_citations_{idx}.xml"
        file_path = os.path.join(base_dir, rel_path)
        write_urlset_xml(file_path, chunk, today, fallback_lastmods=global_cit_lastmods)
        raw_url = f"{GITHUB_RAW_BASE}/{rel_path}"
        cit_sub_urls.append(raw_url)
        print(f"  Wrote {rel_path} ({len(chunk):,} URLs)")

    # Clean up obsolete citation shard files if shard count ever shrinks
    cit_idx = len(cit_chunks) + 1
    while True:
        old_cit = os.path.join(base_dir, f"sitemaps/citations/ntrs_citations_{cit_idx}.xml")
        if os.path.exists(old_cit):
            os.remove(old_cit)
            print(f"  Removed obsolete {old_cit}")
            cit_idx += 1
        else:
            break

    # Citations Sitemap Index
    write_sitemapindex_xml(os.path.join(base_dir, "ntrs_citations_sitemap.xml"), cit_sub_urls, today)
    print(f"  Wrote ntrs_citations_sitemap.xml ({len(cit_sub_urls)} sub-sitemaps)")

    # Unified Flat Citations Sitemap (All 305k Citations for Onyx Web Connector, 43MB)
    write_urlset_xml(os.path.join(base_dir, "ntrs_citations_all.xml"), citation_urls, today, fallback_lastmods=global_cit_lastmods)
    print(f"  Wrote ntrs_citations_all.xml ({len(citation_urls):,} URLs)")

    # 6. Generate Master Sitemap Index (Modern Baseline + 2026 + Future Annuals + Historical PDFs + Citations)
    print("\n=== Step 6: Generating Master Sitemap Index ===")
    active_pdf_subs = [
        f"{GITHUB_RAW_BASE}/sitemaps/pdf/ntrs_pdf_modern.xml",
        f"{GITHUB_RAW_BASE}/sitemaps/pdf/ntrs_pdf_2026.xml"
    ] + future_subs
    master_subs = active_pdf_subs + pdf_sub_urls + cit_sub_urls
    write_sitemapindex_xml(os.path.join(base_dir, "ntrs_sitemap.xml"), master_subs, today)
    print(f"  Wrote ntrs_sitemap.xml ({len(master_subs)} total sub-sitemaps)")

    # Unified Flat Master Sitemap (compressed .xml.gz to keep under GitHub 50MB limit)
    write_urlset_xml(os.path.join(base_dir, "ntrs_all.xml.gz"), all_pdf_urls + citation_urls, today, compress=True)
    print(f"  Wrote ntrs_all.xml.gz ({len(all_pdf_urls) + len(citation_urls):,} URLs, compressed ~3.4MB)")

    # 7. Write Plain Text URL Lists
    print("\n=== Step 7: Writing Plain Text URL Lists ===")
    write_txt_list(os.path.join(base_dir, "ntrs_pdf_urls.txt"), historical_pdf_urls)
    write_txt_list(os.path.join(base_dir, "ntrs_pdf_historical_urls.txt"), historical_pdf_urls)
    write_txt_list(os.path.join(base_dir, "ntrs_pdf_modern_urls.txt"), modern_pdf_urls)
    write_txt_list(os.path.join(base_dir, "ntrs_pdf_2026_urls.txt"), pdf_2026_urls)
    for y, u_list in sorted(future_year_urls.items()):
        write_txt_list(os.path.join(base_dir, f"ntrs_pdf_{y}_urls.txt"), u_list)
    write_txt_list(os.path.join(base_dir, "ntrs_pdf_complete_urls.txt"), all_pdf_urls)
    write_txt_list(os.path.join(base_dir, "ntrs_citations_urls.txt"), citation_urls)
    write_txt_list(os.path.join(base_dir, "ntrs_all_urls.txt"), all_pdf_urls + citation_urls)
    print("  Wrote plain text URL lists.")

    total_time = time.time() - start_time
    print(f"\nAll operations completed successfully in {total_time:.2f}s ({total_time / 60:.2f} mins).")

if __name__ == "__main__":
    main()
