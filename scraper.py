#!/usr/bin/env python3
"""
Institutional Allocator Job Scraper
Pulls jobs from Apify dataset + supplemental sources and filters for
institutional allocator roles.
"""

import requests
import csv
import json
import os
import re
import sys
from datetime import datetime, timezone
from html import escape

try:
    from bs4 import BeautifulSoup
except ImportError:
    print("beautifulsoup4 not installed — run: pip install beautifulsoup4 lxml")
    sys.exit(1)

# ── Configuration ────────────────────────────────────────────────────────────
# Token is read from .env file (never committed to git)
import pathlib, re as _re
_env = pathlib.Path(__file__).parent / ".env"
_env_vars = dict(_re.findall(r'^([A-Z_]+)=(.+)$', _env.read_text(), _re.M)) if _env.exists() else {}
APIFY_TOKEN    = _env_vars.get("APIFY_TOKEN", os.environ.get("APIFY_TOKEN", ""))
GH_TOKEN       = _env_vars.get("GH_TOKEN", os.environ.get("GH_TOKEN", ""))
# Actor Task IDs — stable IDs that always point to the latest run
ACTOR_TASK_IDS = ["jDown13k7veexhpaZ", "iJ7jIqOFzpvnWWtpk", "7VDcxoQjS4RJCp3MQ", "7CkdmGSDpEHQVhgQH",
                  "kmitchell123~career-site-job-listing-api-task-6"]  # pilot (6m backfill; switch to 24h after first ingest)
# Fallback static dataset IDs — cleared once historical data is in the CSV
FALLBACK_DATASET_IDS = []   # old backfill IDs removed (all returned 404)
MANUAL_SHEET_CSV = "https://docs.google.com/spreadsheets/d/e/2PACX-1vRF3eiU7dmS8SZBWNz1lffxJHkSJ8yGsK8K_HVyIv5s-kei7TNdcjybHo1mitXO7O-uRmtQ_-eNgbp4/pub?output=csv"
MANUAL_SHEET_URL = "https://docs.google.com/spreadsheets/d/e/2PACX-1vRF3eiU7dmS8SZBWNz1lffxJHkSJ8yGsK8K_HVyIv5s-kei7TNdcjybHo1mitXO7O-uRmtQ_-eNgbp4/pubhtml"
APIFY_BASE      = "https://api.apify.com/v2/datasets/{dataset_id}/items"
APIFY_TASK_BASE = "https://api.apify.com/v2/actor-tasks/{task_id}/runs"
JOB_MAX_AGE_DAYS = 60  # drop jobs older than this from the CSV
OUTPUT_DIR        = os.path.dirname(os.path.abspath(__file__))
CSV_PATH          = os.path.join(OUTPUT_DIR, "allocator_jobs.csv")
HTML_PATH         = os.path.join(OUTPUT_DIR, "dashboard.html")
ADMIN_PATH        = os.path.join(OUTPUT_DIR, "admin.html")
OVERVIEW_PATH     = os.path.join(OUTPUT_DIR, "overview.html")   # the "Dashboard" page: platform summary for partners
HIDDEN_JOBS_PATH  = os.path.join(OUTPUT_DIR, "hidden_jobs.txt")

FETCH_LIMIT = 1000   # items per page

def _load_phrase_list(filename: str) -> list[str]:
    """Read a keyword list from data/<filename>: one phrase per line, '#' starts a comment.
    Stops the run if the file is missing or empty - an empty include list would drop every job."""
    path = pathlib.Path(__file__).parent / "data" / filename
    try:
        phrases = [l.strip().lower() for l in path.read_text(encoding="utf-8").splitlines()
                   if l.strip() and not l.strip().startswith("#")]
    except OSError as e:
        sys.exit(f"STOP: cannot read data/{filename}: {e}")
    if not phrases:
        sys.exit(f"STOP: data/{filename} has no phrases - refusing to run (would filter out every job).")
    return phrases


def _phrase_regex(phrases: list[str]):
    """One regex for a phrase list. A plain phrase matches anywhere in the title; a phrase written
    with a leading '=' (e.g. '=hr') matches only as a whole word, for short terms that would
    otherwise hit the middle of other words."""
    plain = [_re.escape(p) for p in phrases if not p.startswith("=")]
    whole = [_re.escape(p[1:].strip()) for p in phrases if p.startswith("=")]
    parts = plain + ([r"\b(?:" + "|".join(whole) + r")\b"] if whole else [])
    return _re.compile("|".join(parts))


def _load_optional_phrases(filename: str) -> list[str]:
    """Like _load_phrase_list but the file may be missing or empty (a blocklist has nothing by default)."""
    path = pathlib.Path(__file__).parent / "data" / filename
    try:
        return [l.strip().lower() for l in path.read_text(encoding="utf-8").splitlines()
                if l.strip() and not l.strip().startswith("#")]
    except OSError:
        return []



# ── Role-type keywords (must appear in job title): edit data/title_include.txt ──
LAYER2_TITLE_KEYWORDS = _load_phrase_list("title_include.txt")
_INCLUDE_RE = _phrase_regex(LAYER2_TITLE_KEYWORDS)

# ── Exclusion keywords: edit data/title_exclude.txt (no code change needed) ──
EXCLUDE_TITLE_KEYWORDS = _load_phrase_list("title_exclude.txt")
_EXCLUDE_RE = _phrase_regex(EXCLUDE_TITLE_KEYWORDS)

# ── Companies never to accept (look-alike names): edit data/exclude_companies.txt ──
EXCLUDE_COMPANIES = _load_optional_phrases("exclude_companies.txt")


def _company_excluded(name: str) -> bool:
    name = (name or "").lower()
    return any(p in name for p in EXCLUDE_COMPANIES)

CSV_COLUMNS = ["title", "company", "location", "date_posted", "url", "description", "job_type", "source", "date_added",
               "job_country", "job_state", "seniority",
               "org_priority", "org_sector", "org_region", "org_hq", "org_size_b", "experience_years", "status", "metro"]
EXTRA_COLUMNS = CSV_COLUMNS[9:]

RUN_ERRORS: list[str] = []   # any fetch problem is recorded here; main() exits non-zero if non-empty

# Browser-like headers to avoid 403s on stricter sites
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


# ── API helpers ──────────────────────────────────────────────────────────────

def _fetch_items(dataset_id: str, extra_params: dict = None) -> list[dict]:
    """Fetch items from an Apify dataset with optional extra params (e.g. date filter)."""
    url = APIFY_BASE.format(dataset_id=dataset_id)
    items = []
    offset = 0
    params_base = {"token": APIFY_TOKEN, "limit": FETCH_LIMIT}
    if extra_params:
        params_base.update(extra_params)

    while True:
        params = {**params_base, "offset": offset}
        try:
            resp = requests.get(url, params=params, timeout=60)
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            print(f"  HTTP error: {e}")
            RUN_ERRORS.append(f"dataset {dataset_id}: HTTP error {e}")
            return items
        except requests.exceptions.RequestException as e:
            print(f"  Request error: {e}")
            RUN_ERRORS.append(f"dataset {dataset_id}: request error {e}")
            return items

        page = resp.json()
        if isinstance(page, list):
            batch = page
        elif isinstance(page, dict):
            batch = page.get("items", page.get("data", []))
        else:
            batch = []

        if not batch:
            break

        items.extend(batch)
        print(f"  Fetched {len(items)} items so far …")

        if len(batch) < FETCH_LIMIT:
            break
        offset += FETCH_LIMIT

    print(f"Total raw items fetched: {len(items)}")
    return items


APIFY_API = "https://api.apify.com/v2"
ACTOR_SLUG = "fantastic-jobs~career-site-job-listing-api"
ONE_OFF_WINDOW_HOURS = 72     # an unscheduled (manual) task is ingested for this long after its last run
STALE_ERROR_HOURS    = 48     # a scheduled task with no successful run in this long counts as a failure


def _api_get(path: str, params: dict | None = None):
    resp = requests.get(f"{APIFY_API}{path}", params={"token": APIFY_TOKEN, **(params or {})}, timeout=30)
    resp.raise_for_status()
    body = resp.json()
    return body.get("data", body) if isinstance(body, dict) else body


def discover_tasks() -> list[dict] | None:
    """All of this account's tasks for the job-listing actor, each flagged if an enabled schedule runs it.
    Returns None if discovery fails (the caller then falls back to ACTOR_TASK_IDS)."""
    try:
        actor_id = _api_get(f"/acts/{ACTOR_SLUG}")["id"]
        tasks = _api_get("/actor-tasks", {"limit": 1000}).get("items", [])
        schedules = _api_get("/schedules", {"limit": 1000}).get("items", [])
        scheduled = set()
        for sch in schedules:
            if sch.get("isEnabled", True):
                for act in sch.get("actions", []) or []:
                    if act.get("type") == "RUN_ACTOR_TASK" and act.get("actorTaskId"):
                        scheduled.add(act["actorTaskId"])
        return [{"id": t["id"], "name": t.get("name", t["id"]), "scheduled": t["id"] in scheduled}
                for t in tasks if t.get("actId") == actor_id]
    except Exception as e:
        print(f"  [WARN] Task discovery failed ({type(e).__name__}: {e}); using the built-in task list.")
        return None


def _get_latest_run(task_id: str) -> tuple[str | None, datetime | None]:
    """Return (dataset ID, finish time) of the most recent successful run of an actor task."""
    url = APIFY_TASK_BASE.format(task_id=task_id)
    try:
        resp = requests.get(url, params={"token": APIFY_TOKEN, "limit": 1, "desc": "true", "status": "SUCCEEDED"}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and "data" in data:
            data = data["data"]
        items = data if isinstance(data, list) else data.get("items", [])
        if items:
            fin = items[0].get("finishedAt") or items[0].get("startedAt")
            when = datetime.fromisoformat(fin.replace("Z", "+00:00")) if fin else None
            return items[0].get("defaultDatasetId"), when
    except Exception as e:
        print(f"  [WARN] Could not fetch latest run for task {task_id}: {type(e).__name__}: {e}")
        RUN_ERRORS.append(f"task {task_id}: could not fetch latest run ({type(e).__name__})")
    return None, None


def _has_any_run(task_id: str) -> bool:
    """True if the task has at least one run of any status (a failed one counts)."""
    try:
        resp = requests.get(APIFY_TASK_BASE.format(task_id=task_id),
                            params={"token": APIFY_TOKEN, "limit": 1, "desc": "true"}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        data = data.get("data", data) if isinstance(data, dict) else data
        items = data if isinstance(data, list) else data.get("items", [])
        return bool(items)
    except Exception:
        return True       # can't tell: be cautious and treat it as a real problem


def fetch_recent_items(now: datetime | None = None) -> list[dict]:
    """Fetch items from the latest run of every relevant task, found automatically:
    scheduled tasks always (and a stale one is flagged as a failure); unscheduled tasks only for a few
    days after their last run, so a manual backfill is ingested once and then drops out."""
    now = now or datetime.now(timezone.utc)
    found = discover_tasks()
    if found is None:
        tasks = [{"id": t, "name": t, "scheduled": True} for t in ACTOR_TASK_IDS]
    else:
        tasks = found
    print(f"  [Tasks] {len(tasks)} task(s) for this actor ({sum(t['scheduled'] for t in tasks)} scheduled).")
    all_items = []

    for t in tasks:
        task_id, label = t["id"], f"{t['name']} ({t['id']})"
        ds_id, when = _get_latest_run(task_id)
        age_h = (now - when).total_seconds() / 3600 if when else None
        if not ds_id:
            if t["scheduled"] and _has_any_run(task_id):
                print(f"  [WARN] Scheduled task {label} has runs but none succeeded.")
                RUN_ERRORS.append(f"task {label}: has runs but none succeeded")
            elif t["scheduled"]:
                print(f"  [Tasks] scheduled task {label} has not run yet (waiting for its first run).")
            else:
                print(f"  [Tasks] skipping {label}: never run successfully.")
            continue
        if not t["scheduled"] and age_h is not None and age_h > ONE_OFF_WINDOW_HOURS:
            print(f"  [Tasks] skipping {label}: unscheduled, last run {age_h:.0f}h ago (already ingested).")
            continue
        if t["scheduled"] and age_h is not None and age_h > STALE_ERROR_HOURS:
            print(f"  [WARN] Scheduled task {label} last succeeded {age_h:.0f}h ago.")
            RUN_ERRORS.append(f"task {label}: last successful run was {age_h:.0f}h ago")
        print(f"Fetching dataset {ds_id} for task {label} …")
        items = _fetch_items(ds_id)
        print(f"  {len(items)} items fetched.")
        all_items.extend(items)

    return all_items


def fetch_one_time_datasets() -> list[dict]:
    """Fetch items from one-time historical datasets, filtered to last JOB_MAX_AGE_DAYS days by date_posted."""
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=JOB_MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    all_items = []
    for ds_id in FALLBACK_DATASET_IDS:
        print(f"Fetching historical dataset {ds_id} (excluding jobs before {cutoff}) …")
        items = _fetch_items(ds_id)
        # Filter out jobs older than JOB_MAX_AGE_DAYS; use createdAt as fallback if no date_posted
        filtered = []
        for item in items:
            dp = (item.get("date_posted") or item.get("datePosted") or item.get("date") or "")[:10]
            if dp:
                if dp < cutoff:
                    continue
            else:
                created = (item.get("createdAt") or "")[:10]
                if created and created < cutoff:
                    continue
            filtered.append(item)
        print(f"  {len(filtered)} of {len(items)} items within date range.")
        all_items.extend(filtered)
    return all_items


def load_csv_jobs() -> list[dict]:
    """Load existing jobs from the CSV as the historical base."""
    p = pathlib.Path(CSV_PATH)
    if not p.exists():
        return []
    jobs = []
    with open(CSV_PATH, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            jobs.append({
                "title":       row.get("title", ""),
                "company":     row.get("company", ""),
                "location":    row.get("location", ""),
                "date_posted": row.get("date_posted", ""),
                "url":         row.get("url", ""),
                "description": row.get("description", ""),
                "job_type":    row.get("job_type", ""),
                "source":      row.get("source", "Apify"),
                "date_added":  row.get("date_added", "") or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                **{c: row.get(c, "") for c in EXTRA_COLUMNS},
            })
    print(f"  Loaded {len(jobs)} jobs from existing CSV.")
    return jobs


# ── Filtering ────────────────────────────────────────────────────────────────

def _text_from_item(item: dict) -> str:
    """Combine all searchable text fields into one lowercase string."""
    fields = [
        item.get("title", ""),
        item.get("positionName", ""),
        item.get("jobTitle", ""),
        # Apify dataset field names
        item.get("organization", ""),
        item.get("company", ""),
        item.get("companyName", ""),
        item.get("employer", ""),
        item.get("description_text", ""),
        item.get("description", ""),
        item.get("jobDescription", ""),
        item.get("summary", ""),
        item.get("ai_core_responsibilities", ""),
        item.get("ai_requirements_summary", ""),
        # taxonomies / keywords lists
        " ".join(item.get("ai_taxonomies_a", []) or []),
        " ".join(item.get("ai_keywords", []) or []),
        item.get("jobType", ""),
        item.get("sector", ""),
        item.get("industry", ""),
        item.get("category", ""),
    ]
    return " ".join(str(f) for f in fields if f).lower()


def _title_from_item(item: dict) -> str:
    """Return the job title as a lowercase string."""
    return (
        item.get("title") or item.get("positionName") or item.get("jobTitle") or ""
    ).lower()


def _org_text_from_item(item: dict) -> str:
    """Return org-focused fields (name + industry/sector/description) as lowercase."""
    fields = [
        item.get("organization", ""),
        item.get("company", ""),
        item.get("companyName", ""),
        item.get("employer", ""),
        item.get("sector", ""),
        item.get("industry", ""),
        item.get("category", ""),
        " ".join(item.get("ai_taxonomies_a", []) or []),
        " ".join(item.get("ai_keywords", []) or []),
        # Include first 800 chars of description for org-type context
        (item.get("description_text") or item.get("description") or "")[:800],
    ]
    return " ".join(str(f) for f in fields if f).lower()


_ORG_DOMAINS = None
_ORG_META = None


_MATCHERS: dict = {}


def _match_org(table: dict, company: str):
    """Look up a company in a search_term-keyed table: exact match first, then the longest term that
    appears in the company name as whole words ('Careers at KKR' -> 'kkr', 'Berkshire Group, LLC' ->
    'berkshire group'). With locked domains this also catches look-alikes such as 'Weber Blackstone'.
    One compiled pattern per table (cached), so a large firm list stays fast."""
    c = (company or "").strip().lower()
    if c in table:
        return table[c]
    cached = _MATCHERS.get(id(table))
    if cached is None or cached[0] is not table:
        terms = sorted(table, key=len, reverse=True)
        rx = _re.compile(r"(?=(?<![a-z0-9])(" + "|".join(_re.escape(x) for x in terms) + r")(?![a-z0-9]))") if terms else None
        cached = (table, rx, {})
        _MATCHERS[id(table)] = cached
    _, rx, memo = cached
    if rx is None:
        return None
    if c not in memo:
        hits = [m.group(1) for m in rx.finditer(c)]
        memo[c] = table[max(hits, key=len)] if hits else None
    return memo[c]


def _load_org_meta() -> dict:
    """search_term (lowercase) -> row from data/orgs.csv (priority, sector, region, hq, size_b)."""
    global _ORG_META
    if _ORG_META is None:
        _ORG_META = {}
        path = pathlib.Path(__file__).parent / "data" / "orgs.csv"
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    t = (r.get("search_term") or r.get("org_name") or "").strip().lower()
                    if t:
                        _ORG_META.setdefault(t, r)      # first row wins when firms share a term (parent listed first)
                    for a in (r.get("aliases") or "").split("|"):
                        if a.strip():
                            _ORG_META.setdefault(a.strip().lower(), r)
        except FileNotFoundError:
            pass
    return _ORG_META


# Words a job feed tacks onto a firm's name ("Careers at KKR", "General Atlantic - Campus", "NEPC, LLC").
_NAME_FILLER = set("""careers career jobs job internships internship campus recruiting university student students early talent
page site at the of inc incorporated llc l l c lp l p llp ltd limited co corp corporation company ag sa plc nv
trust""".split())   # not "group": "The Wilshire Group" is a different company from Wilshire


# ── Job function (what the role is for), from the title. Shown as the Function filter on the public board. ──
FUNCTIONS = ["Investment", "Investor Relations / Capital Formation", "Operations", "Finance", "Legal", "Technology"]

def _any(t: str, pats) -> bool:
    return any(_re.search(p, t) for p in pats)

_FN_INVEST_MARK = [r"\binvest(ment|ments|ing|or)?\b(?! (operations|accounting|reporting|relations|services))", r"\bportfolio manag", r"\bprivate equity\b", r"\bventure\b",
                   r"\bgrowth equity\b", r"\bbuyout", r"\bcredit\b", r"\bdeal", r"\bunderwrit", r"\bacquisition", r"\bco-?invest", r"\bsecondaries\b", r"\bresearch\b",
                   r"\btrad(er|ing)\b", r"\bquant"]
_FN_LEGAL = [r"\blegal\b", r"\bcounsel\b", r"\battorney", r"\blawyer", r"\bparalegal", r"\bcompliance\b", r"\bconformit", r"\bjuridique", r"\bavocat",
             r"\bmarket abuse\b", r"\btrade surveillance\b", r"^ ?(senior |sr\.? )?surveillance associate"]
_FN_IR = [r"\binvestor relations?\b", r"\bcapital formation\b", r"\bfundrais", r"\bcapital raising\b",
          r"\bclient (relations|relationship|service|solutions|coverage|portfolio|success|experience|projections|investment strategy)", r"\brelationship manag",
          r"\bbusiness development\b", r"\binvestor (services|solutions|engagement|product)", r"\bproduct specialist", r"\bdistribution\b", r"\bmarketing\b",
          r"\binstitutional (sales|client)", r"\bsales\b", r"\b(strategic|commercial|customer|global|insurance|distribution) partnerships?\b", r"&\s*partnerships\b",
          r"\bglobal client", r"\bpublic relations\b", r"\bcommunications\b", r"\bcorporate affairs\b", r"\bbrand\b", r"\bhead of product\b", r"\bproduct strategy\b",
          r"\bpricing & packaging\b", r"\bsolution manager\b"]
_FN_TECH = [r"\bengineer", r"\bdeveloper", r"\bd[ée]veloppeu", r"\bsoftware\b", r"\binformation (technology|security)\b", r"\bcyber", r"\bdevops\b",
            r"\bdata (engineer|platform|architect|infrastructure)", r"\bdata scien", r"^ ?(senior |sr\.? )?data analyst\b", r"\barchitect\b",
            r"\bit (support|service|manager|analyst|director|operations)", r"\bhelp ?desk\b", r"\bdesk(side|top) support\b", r"\bsystems? (administrator|analyst|engineer)",
            r"\benterprise technology\b", r"\btechnology\b", r"\bmachine learning\b", r"\bai\b", r"\bsalesforce\b", r"\bsql\b", r"\bdatabase", r"\bbases de donn",
            r"\bcorporate security\b", r"\bsecurity operations\b", r"\bdev\b", r"\bnetwork (engineer|administrator)", r"\bidentity and access\b", r"\bproduct manager\b",
            r"\bbusiness intelligence\b", r"\bbusiness analyst\b", r"\biv&v\b", r"\bvalidation & verification\b"]
_FN_FINANCE = [r"\baccount(ing|ant)\b", r"\bcontroller\b", r"\bcomptroller\b", r"\bfinance\b", r"\bfinancial (reporting|planning|analyst|accounting|controller|operations)",
               r"\bfp&a\b", r"\btax\b", r"\btreasury\b", r"\baudit", r"\bvaluation", r"\bcfo\b", r"\bchief financial", r"\bpayroll\b", r"\bfund account", r"\bexpense",
               r"\bcomptab", r"\bfinancier"]
_FN_NOT_FINANCE = [r"\b(fund|structured|leveraged|project|infrastructure|real estate|asset[- ]based|asset[- ]backed|specialty|acquisition|commercial) finance\b",
                   r"\boriginat", r"\bsecondaries\b.*\bfinance\b"]
_FN_OPS = [r"\boperations?\b", r"\boperational\b", r"\bops\b", r"\bmiddle office\b", r"\bback office\b", r"\badministrat", r"\bonboarding\b", r"\bsettlement",
           r"\breconciliation", r"\bcoo\b", r"\bchief operating", r"\bproject (manag|and)\b", r"\bprogram manag", r"\bprocurement\b", r"\bvendor", r"\breporting\b",
           r"\bperformance (analyst|measurement|reporting)", r"\bexecutive (assistant|support)\b", r"\bhuman resources\b", r"\bhr\b", r"\btalent\b", r"\brecruit",
           r"\bpeople\b", r"\bcorporate services\b", r"\bcorporate actions\b", r"\bfacilities\b", r"\boffice manag", r"\bchief of staff\b", r"\btransformation\b",
           r"\bprocess\b", r"\benablement\b", r"\bdata (management|quality|operations|governance)"]


def function_label(title: str) -> str:
    """What the job is for, from its title: one of FUNCTIONS. Specific support-function words win over the default
    (Investment), except where they describe the investing itself ('Asset-Backed Finance', 'Quantitative Researcher')."""
    t = " " + (title or "").lower().replace("&amp;", "&") + " "
    if _any(t, _FN_LEGAL):
        return "Legal"
    if _any(t, _FN_IR):
        return "Investor Relations / Capital Formation"
    if _any(t, [r"\binvestment (operations|accounting|reporting|services)\b", r"\bfund operations\b"]):
        return "Finance" if "accounting" in t else "Operations"
    if _any(t, [r"\bresearcher\b", r"\bresearch (analyst|associate)\b", r"\bquantitative (research|business analyst)"]) and not _any(t, [r"developer|engineer|\bdev\b"]):
        return "Investment"
    tech_word_only = _any(t, [r"\btechnology\b"]) and not _any(t, [r"engineer|developer|software|cyber|devops|architect|enterprise technology"])
    if _any(t, _FN_TECH) and not (tech_word_only and _any(t, _FN_INVEST_MARK)):
        return "Technology"
    if _any(t, _FN_FINANCE) and not _any(t, _FN_NOT_FINANCE):
        return "Finance"
    if _any(t, _FN_OPS) and not _any(t, [r"\boperating partner\b", r"\bportfolio operations\b"]):
        return "Operations"
    return "Investment"


def firm_name(company: str) -> str:
    """One display name per firm for the public board and Organization Directory.
    A company name maps to the firm's org_name in data/orgs.csv when it equals the firm's search_term or an alias,
    or when it contains the search_term and everything else in it is filler ('Careers at KKR' -> 'KKR',
    'Bridgewater Associates Campus Recruiting' -> 'Bridgewater Associates'). Anything else keeps the feed's name,
    so 'Apollo Information Systems' is not shown as Apollo. To merge another spelling, add it to that firm's aliases."""
    raw = (company or "").strip()
    meta = _load_org_meta()
    c = raw.lower()
    r = meta.get(c)
    if r is None:
        r = _match_org(meta, c)
        if r is not None:
            terms = [t for t, row in meta.items() if row is r and _re.search(r"(?<![a-z0-9])" + _re.escape(t) + r"(?![a-z0-9])", c)]
            rest = c.replace(max(terms, key=len), " ") if terms else c
            if any(w not in _NAME_FILLER for w in _re.findall(r"[a-z0-9]+", rest)):
                r = None
    return ((r or {}).get("org_name") or "").strip() or raw


def write_run_report(raw: list[dict], kept: list[dict]) -> None:
    """Per-firm coverage: jobs returned by Apify vs jobs kept. Flags firms with zero."""
    from collections import Counter
    def _name(i): return str(i.get("organization") or i.get("company") or "").strip().lower()
    terms = {t: t for t in _load_org_meta()}
    def _term(i):
        n = _name(i)
        return _match_org(terms, n) or n
    valid = [i for i in raw if passes_layer1(i)]
    raw_c, kept_c = Counter(_term(i) for i in valid), Counter(_term(i) for i in kept)
    reject_c = Counter(_term(i) for i in raw if not passes_layer1(i))
    rows = []
    for term, r in _load_org_meta().items():
        rows.append({"firm": r.get("org_name", term), "search_term": r.get("search_term", ""),
                     "priority": r.get("priority", ""), "raw_jobs": raw_c.get(term, 0),
                     "kept_jobs": kept_c.get(term, 0), "lookalikes_rejected": reject_c.get(term, 0)})
    if not rows:
        return
    with open("run_report.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)
    silent = [r["firm"] for r in rows if r["raw_jobs"] == 0]
    print(f"\n  [Coverage] {len(rows) - len(silent)} of {len(rows)} tracked firms returned jobs.")
    if silent:
        print(f"  [Coverage] No jobs from: {', '.join(silent)}")

def _load_org_domains() -> dict:
    """search_term (lowercase) -> locked domain, from data/orgs.csv. Only firms with a locked domain."""
    global _ORG_DOMAINS
    if _ORG_DOMAINS is None:
        _ORG_DOMAINS = {}
        path = pathlib.Path(__file__).parent / "data" / "orgs.csv"
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    d = (r.get("domain") or "").strip().lower()
                    t = (r.get("search_term") or r.get("org_name") or "").strip().lower()
                    if d and t:
                        _ORG_DOMAINS[t] = d
        except FileNotFoundError:
            pass
    return _ORG_DOMAINS


# ── Scoped firms: only one division wanted (data/scoped_orgs.csv) ──────────────
_SCOPES = None


def _load_scopes() -> list[dict]:
    global _SCOPES
    if _SCOPES is None:
        _SCOPES = []
        path = pathlib.Path(__file__).parent / "data" / "scoped_orgs.csv"
        try:
            lines = [l for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.lstrip().startswith("#")]
        except OSError:
            lines = []
        for r in csv.DictReader(lines):
            name = (r.get("company") or "").strip().lower()
            if not name:
                continue
            split = lambda v: [x.strip().lower() for x in (v or "").split("|") if x.strip()]
            try:
                cap = int(r.get("cap") or 0)
            except ValueError:
                cap = 0
            _SCOPES.append({"name": name,
                            # company may list several spellings separated by |
                            "name_re": _re.compile(r"(?<![a-z0-9])(?:" + "|".join(_re.escape(x.strip()) for x in name.split("|") if x.strip()) + r")(?![a-z0-9])"),
                            "require": _phrase_regex(split(r.get("require_any"))) if split(r.get("require_any")) else None,
                            "and_any": _phrase_regex(split(r.get("and_any"))) if split(r.get("and_any")) else None,
                            "exclude": _phrase_regex(split(r.get("exclude_any"))) if split(r.get("exclude_any")) else None,
                            "cap": cap})
    return _SCOPES


def scope_for(company: str):
    c = (company or "").strip().lower()
    for sc in _load_scopes():
        if sc["name_re"].search(c):
            return sc
    return None


def scope_title_ok(sc: dict, title: str) -> bool:
    t = (title or "").lower()
    if sc["require"] and not sc["require"].search(t):
        return False
    if sc.get("and_any") and not sc["and_any"].search(t):      # optional second group that must also match
        return False
    if sc["exclude"] and sc["exclude"].search(t):
        return False
    # the shared exclusion list (data/title_exclude.txt) still applies, except that a firm's own division name
    # ("Asset & Wealth Management") must not trip its 'wealth management' phrase
    t = _re.sub(r"asset\s*(?:&|and)\s*wealth management", " ", t)
    return not _EXCLUDE_RE.search(t)


def apply_scope_caps(jobs: list[dict]) -> list[dict]:
    """Keep each scoped firm's newest `cap` jobs (cap 0 = no cap). Other firms are untouched."""
    kept, counts = [], {}
    for j in sorted(jobs, key=lambda j: j.get("date_posted") or "", reverse=True):
        sc = scope_for(j.get("company"))
        if sc and sc["cap"]:
            if counts.get(sc["name"], 0) >= sc["cap"]:
                continue
            counts[sc["name"]] = counts.get(sc["name"], 0) + 1
        kept.append(j)
    kept_ids = {id(j) for j in kept}
    return [j for j in jobs if id(j) in kept_ids]       # original order


def passes_layer1(item: dict) -> bool:
    """Layer 1: domain allowlist. If the job's company name matches a firm in
    data/orgs.csv that has a locked domain, the job's domain must equal it
    (blocks look-alike companies, e.g. wrong 'Citadel'). Other orgs pass."""
    org = str(item.get("organization") or "").strip().lower()
    dom = str(item.get("domain_derived") or "").strip().lower()
    if _company_excluded(org):
        return False
    expected = _match_org(_load_org_domains(), org)
    if expected:
        if not dom:                       # some job sources give no domain: accept only an exact firm-name match
            return org in _load_org_domains()
        return dom == expected or dom.endswith("." + expected)
    return True


def passes_layer2(item: dict) -> bool:
    """Layer 2: title must contain at least one relevant investment keyword."""
    title = _title_from_item(item)
    return bool(_INCLUDE_RE.search(title))


def passes_exclusions(item: dict) -> bool:
    """Return False if the title contains any exclusion keyword."""
    title = _title_from_item(item)
    return not _EXCLUDE_RE.search(title)


# US states (full names + abbreviations) and Canadian provinces
US_GEO = [
    "united states", " usa", ", us,", ", us ", "u.s.",
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas",
    "utah", "vermont", "virginia", "washington", "west virginia",
    "wisconsin", "wyoming", "washington, d.c", "washington dc",
    # Major cities
    "new york", "boston", "chicago", "los angeles", "san francisco",
    "seattle", "denver", "dallas", "houston", "miami", "atlanta",
    "philadelphia", "minneapolis", "charlotte", "baltimore", "austin",
    "portland", "nashville", "pittsburgh", "st. louis", "detroit",
    "salt lake city", "hartford", "stamford", "greenwich",
]
CANADA_GEO = [
    "canada", "ontario", "quebec", "british columbia", "alberta",
    "manitoba", "saskatchewan", "nova scotia", "new brunswick",
    "toronto", "montreal", "vancouver", "calgary", "edmonton", "ottawa",
]
NORTH_AMERICA_GEO = US_GEO + CANADA_GEO


def passes_geo(item: dict) -> bool:
    """Keep only jobs located in the United States or Canada."""
    loc_derived = item.get("locations_derived") or []
    location = (
        loc_derived[0] if loc_derived
        else item.get("location") or item.get("jobLocation") or item.get("city") or ""
    ).lower()

    # Also check locations_raw for edge cases
    loc_raw = " ".join(
        str(l) for l in (item.get("locations_raw") or [])
    ).lower()

    combined = location + " " + loc_raw

    # If location is empty/remote with no geography, include by default
    if not combined.strip():
        return True

    return any(kw in combined for kw in NORTH_AMERICA_GEO)


def passes_geo_dict(j: dict) -> bool:
    """Geo filter for already-normalised job dicts (supplemental sources)."""
    location = j.get("location", "").lower()
    if not location:
        return True
    return any(kw in location for kw in NORTH_AMERICA_GEO)


def filter_jobs(items: list[dict]) -> list[dict]:
    total = len(items)
    after_l1, after_l2, after_ex, after_geo = [], [], [], []

    for item in items:
        if not passes_layer1(item):
            continue
        after_l1.append(item)
        sc = scope_for(item.get("organization") or item.get("company") or item.get("companyName"))
        if sc:                                   # scoped firm: its own keyword rules replace Layer 2 + exclusions
            if not scope_title_ok(sc, _title_from_item(item)):
                continue
            after_l2.append(item); after_ex.append(item)
            if passes_geo(item):
                after_geo.append(item)
            continue
        if not passes_layer2(item):
            continue
        after_l2.append(item)
        if not passes_exclusions(item):
            continue
        after_ex.append(item)
        if not passes_geo(item):
            continue
        after_geo.append(item)

    print(f"  Raw items            : {total}")
    print(f"  After Layer 1 (org)  : {len(after_l1)}")
    print(f"  After Layer 2 (title): {len(after_l2)}")
    print(f"  After exclusions     : {len(after_ex)}")
    print(f"  After geo filter     : {len(after_geo)}")
    return after_geo


# ── Link check: is the job page still there? ────────────────────────────────
def _link_mode() -> str:
    """env LINK_CHECK_MODE, else data/link_check_mode.txt, else 'report'. Values: report | remove | off."""
    m = os.environ.get("LINK_CHECK_MODE", "").strip().lower()
    if not m:
        try:
            m = (pathlib.Path(__file__).parent / "data" / "link_check_mode.txt").read_text().strip().lower()
        except OSError:
            m = ""
    return m if m in ("report", "remove", "off") else "report"


LINK_CHECK_MODE = _link_mode()
LINK_CHECK_MIN_AGE_DAYS = 7      # only check jobs at least this old (fresh ones are almost surely open)
LINK_CHECK_MAX_PER_RUN  = 600    # cap so a run stays quick and polite


LINK_DETAIL: dict = {}      # url -> short reason for an 'unknown' result, for the log


def _check_one(url: str) -> str:
    """Return 'gone', 'ok' or 'unknown'. 'gone' only on clear signals: 404/410, or Greenhouse's error redirect."""
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12, allow_redirects=True, stream=True)
        status, final = resp.status_code, resp.url or url
        resp.close()
    except requests.exceptions.RequestException as e:
        LINK_DETAIL[url] = type(e).__name__
        return "unknown"
    if status in (404, 410):
        return "gone"
    if "greenhouse.io" in final and "error=true" in final:
        return "gone"
    if 200 <= status < 300:
        return "ok"
    LINK_DETAIL[url] = str(status)
    return "unknown"          # 403 / 429 / 5xx etc: say nothing rather than guess


def check_links(jobs: list[dict], today=None) -> list[dict]:
    """Check each older non-manual job's page. In 'report' mode nothing is removed; in 'remove' mode
    jobs whose page is clearly gone are dropped. Never raises and never fails the run."""
    if LINK_CHECK_MODE == "off":
        return jobs
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    today = today or datetime.now(timezone.utc).date()
    cutoff = (today - timedelta(days=LINK_CHECK_MIN_AGE_DAYS)).strftime("%Y-%m-%d")
    candidates = [j for j in jobs
                  if j.get("source") != "Manual" and j.get("url", "").startswith("http")
                  and ((j.get("date_posted") or j.get("date_added") or "")[:10] <= cutoff)]
    candidates.sort(key=lambda j: (j.get("date_posted") or j.get("date_added") or ""))   # oldest first
    candidates = candidates[:LINK_CHECK_MAX_PER_RUN]
    print(f"\n  [Link check] mode={LINK_CHECK_MODE}; checking {len(candidates)} job link(s) …")
    try:
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(lambda j: _check_one(j["url"]), candidates))
    except Exception as e:                      # pragma: no cover
        print(f"  [Link check] skipped: {type(e).__name__}: {e}")
        return jobs
    from collections import Counter
    tally = Counter(results)
    print(f"  [Link check] ok={tally['ok']} gone={tally['gone']} unknown={tally['unknown']}")
    if tally["unknown"]:
        from urllib.parse import urlparse
        why = Counter((urlparse(j["url"]).netloc.split(".")[-2:][0] if "." in urlparse(j["url"]).netloc else urlparse(j["url"]).netloc,
                       LINK_DETAIL.get(j["url"], "?")) for j, r in zip(candidates, results) if r == "unknown")
        print("  [Link check] unknown by site/reason: " + ", ".join(f"{h}:{d}={n}" for (h, d), n in why.most_common(10)))
    gone = [j for j, r in zip(candidates, results) if r == "gone"]
    for j in gone[:50]:
        print(f"    gone: {j['company']} | {j['title']} | {j['url']}")
    if LINK_CHECK_MODE != "remove" or not gone:
        if gone:
            print("  [Link check] report-only: nothing removed (set LINK_CHECK_MODE=remove to drop these).")
        return jobs
    gone_ids = {id(j) for j in gone}
    print(f"  [Link check] removed {len(gone_ids)} job(s) whose page is gone.")
    return [j for j in jobs if id(j) not in gone_ids]


# ── Supplemental scrapers ────────────────────────────────────────────────────

def _make_job(title, company, location, url, description="", job_type="", date_posted="", source=""):
    """Build a normalised job dict from raw strings."""
    return {
        "title":       title.strip(),
        "company":     company.strip(),
        "location":    location.strip(),
        "date_posted": date_posted.strip(),
        "url":         url.strip(),
        "description": (description.strip())[:500] + ("…" if len(description.strip()) > 500 else ""),
        "job_type":    job_type.strip(),
        "source":      source,
        "date_added":  datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }


def _get(url, **kwargs):
    """GET with browser headers; return Response or None on failure."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=30, **kwargs)
        r.raise_for_status()
        return r
    except requests.exceptions.RequestException as e:
        print(f"    [WARN] {url}: {e}")
        return None


def scrape_ncpers() -> list[dict]:
    """
    NCPERS pension job board — static HTML blog page.
    Pattern: <h5>Org</h5> followed by <p><a href=...>Title</a></p>
    """
    SOURCE = "NCPERS"
    URL    = "https://www.ncpers.org/blog/online--pension-industry-careers-job-listings-hiring-and-retirement-announcements"
    print(f"\n[{SOURCE}] Fetching …")
    resp = _get(URL)
    if not resp:
        print(f"  [{SOURCE}] Skipped — could not fetch page.")
        return []

    soup = BeautifulSoup(resp.text, "lxml")
    jobs = []

    # Find the main content area
    content = soup.find("div", class_=re.compile(r"entry-content|post-content|field-body", re.I))
    if not content:
        content = soup.find("main") or soup.body

    # Walk h5 tags — each marks an organisation block
    for h5 in content.find_all("h5"):
        org = h5.get_text(strip=True)
        if not org:
            continue
        # Collect <p> siblings until next h5
        sibling = h5.find_next_sibling()
        while sibling and sibling.name != "h5":
            if sibling.name == "p":
                link = sibling.find("a")
                if link and link.get("href"):
                    href = link["href"]
                    # Skip "Follow this link" / apply links — they're secondary
                    if "follow this link" not in link.get_text(strip=True).lower():
                        title = link.get_text(strip=True)
                        if title:
                            jobs.append(_make_job(
                                title=title,
                                company=org,
                                location="",
                                url=href,
                                source=SOURCE,
                            ))
            sibling = sibling.find_next_sibling()

    print(f"  [{SOURCE}] Found {len(jobs)} raw listings.")
    return jobs


def scrape_allocatorjobs() -> list[dict]:
    """
    AllocatorJobs.com — WordPress / Salient theme.
    Job cards: .nectar-post-grid-item  h3.post-heading > a (title + URL)
    Paginates via ?paged=N. CSS gate hides jobs for logged-out users but
    the HTML is server-rendered; we collect what's visible.
    """
    SOURCE   = "AllocatorJobs"
    BASE     = "https://allocatorjobs.com/"
    print(f"\n[{SOURCE}] Fetching …")
    jobs = []
    page = 1

    while True:
        url  = BASE if page == 1 else f"{BASE}page/{page}/"
        resp = _get(url)
        if not resp:
            break

        soup  = BeautifulSoup(resp.text, "lxml")
        cards = soup.select(".nectar-post-grid-item, article.type-post")

        if not cards:
            break

        for card in cards:
            # Title + URL
            title_tag = card.select_one("h3.post-heading a, h2.post-heading a, .entry-title a")
            if not title_tag:
                continue
            title    = title_tag.get_text(strip=True)
            job_url  = title_tag.get("href", "")

            # Company from image alt or card meta
            img      = card.select_one("img")
            company  = img.get("alt", "").strip() if img else ""
            if not company:
                meta = card.select_one(".meta-category a, .cat-links a")
                company = meta.get_text(strip=True) if meta else ""

            # Snippet / description
            snippet  = card.select_one(".meta-excerpt, .entry-summary, p")
            desc     = snippet.get_text(strip=True) if snippet else ""

            if title:
                jobs.append(_make_job(
                    title=title,
                    company=company,
                    location="",
                    url=job_url,
                    description=desc,
                    source=SOURCE,
                ))

        # Check for next page link
        next_link = soup.select_one("a.next.page-numbers, .nav-previous a, a[rel='next']")
        if not next_link:
            break
        page += 1
        if page > 20:   # safety cap
            break

    print(f"  [{SOURCE}] Found {len(jobs)} raw listings.")
    return jobs



def scrape_manual_sheet() -> list[dict]:
    """
    Fetch manually added jobs from the published Google Sheet CSV.
    Columns: Title, Company, Location, URL, Date_Posted
    All manual jobs bypass the Layer 2 / exclusion filters — they are
    assumed to be pre-vetted by the person who added them.
    """
    SOURCE = "Manual"
    print(f"\n[{SOURCE}] Fetching Google Sheet …")
    resp = _get(MANUAL_SHEET_CSV)
    if not resp:
        print(f"  [{SOURCE}] Skipped — could not fetch sheet.")
        return []

    jobs = []
    reader = csv.DictReader(resp.text.splitlines())
    for row in reader:
        title      = (row.get("Job Title") or row.get("Title") or row.get("title") or "").strip()
        company    = (row.get("Company Name") or row.get("Company") or row.get("company") or "").strip()
        location   = (row.get("Location") or row.get("location") or "").strip()
        url        = (row.get("URL") or row.get("url") or "").strip()
        date_posted = (row.get("Date_Posted") or row.get("Date posted") or row.get("date_posted") or "").strip()

        if not title and not url:
            continue  # skip empty rows

        jobs.append(_make_job(
            title=title,
            company=company,
            location=location,
            url=url,
            date_posted=date_posted,
            source=SOURCE,
        ))

    print(f"  [{SOURCE}] Found {len(jobs)} manually added jobs.")
    return jobs


def scrape_ultipro(board_url: str, board_id: str, company: str, location: str) -> list[dict]:
    """
    Generic scraper for UltiPro/UKG job boards using the LoadSearchResults API.
    board_url: base URL e.g. https://recruiting2.ultipro.com/UNI1086TAMIM/JobBoard/36bde31a-...
    board_id:  the GUID in the URL path
    """
    SOURCE   = company
    api_url  = f"{board_url}/JobBoardView/LoadSearchResults"
    print(f"\n[{SOURCE}] Fetching via UltiPro API …")

    order_by = [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}]
    payload = {
        "opportunitySearch": {
            "QueryString": "",
            "Filters": [],
            "Top": 100,
            "Skip": 0,
            "OrderBy": order_by,
        }
    }

    try:
        post_headers = {**HEADERS, "Content-Type": "application/json", "Referer": board_url}
        resp = requests.post(api_url, json=payload, headers=post_headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        print(f"  [{SOURCE}] Failed: {{e}}")
        return []

    opportunities = data.get("opportunities", [])
    jobs = []
    for opp in opportunities:
        title       = (opp.get("Title") or opp.get("title") or "").strip()
        opp_id      = opp.get("Id") or opp.get("id") or ""
        job_url     = f"{board_url}/OpportunityDetail?opportunityId={opp_id}" if opp_id else board_url
        date_raw    = opp.get("PostedDate") or opp.get("postedDate") or ""
        if date_raw and "T" in date_raw:
            date_raw = date_raw.split("T")[0]
        loc = opp.get("Location") or opp.get("location") or location

        if title:
            jobs.append(_make_job(
                title=title,
                company=company,
                location=loc,
                url=job_url,
                date_posted=date_raw,
                source=SOURCE,
            ))

    print(f"  [{SOURCE}] Found {len(jobs)} jobs.")
    return jobs


def scrape_utimco() -> list[dict]:
    return scrape_ultipro(
        board_url="https://recruiting2.ultipro.com/UNI1086TAMIM/JobBoard/36bde31a-2829-41f6-8302-00354faf172a",
        board_id="36bde31a-2829-41f6-8302-00354faf172a",
        company="UTIMCO",
        location="Austin, TX",
    )


def scrape_all_supplemental() -> list[dict]:
    """Run all supplemental scrapers and return merged, deduped list."""
    all_jobs = []
    all_jobs.extend(scrape_ncpers())
    all_jobs.extend(scrape_allocatorjobs())

    all_jobs.extend(scrape_utimco())
    all_jobs.extend(scrape_manual_sheet())
    return all_jobs


# ── Normalisation ────────────────────────────────────────────────────────────

def normalise(item: dict) -> dict:
    """Map various possible field names to our canonical CSV columns."""
    title = (
        item.get("title")
        or item.get("positionName")
        or item.get("jobTitle")
        or "N/A"
    )
    company = (
        item.get("organization")          # primary Apify field
        or item.get("company")
        or item.get("companyName")
        or item.get("employer")
        or "N/A"
    )

    # locations_derived is a list like ["Lake Forest, Illinois, United States"]
    loc_derived = item.get("locations_derived") or []
    location = (
        loc_derived[0] if loc_derived
        else item.get("location")
        or item.get("jobLocation")
        or item.get("city")
        or "N/A"
    )

    date_posted = (
        item.get("date_posted")           # primary Apify field
        or item.get("date")
        or item.get("datePosted")
        or item.get("publishedAt")
        or item.get("postedAt")
        or item.get("createdAt")
        or ""
    )
    # Trim to date only (strip time component if present)
    if date_posted and "T" in date_posted:
        date_posted = date_posted.split("T")[0]

    url = (
        item.get("url")
        or item.get("jobUrl")
        or item.get("applyUrl")
        or item.get("link")
        or ""
    )

    description_raw = (
        item.get("description_text")      # primary Apify field (full text)
        or item.get("description")
        or item.get("jobDescription")
        or item.get("summary")
        or item.get("ai_core_responsibilities")
        or ""
    )
    description = description_raw[:500] + ("…" if len(description_raw) > 500 else "")

    # employment_type is a list in Apify data
    raw_et = item.get("employment_type") or item.get("ai_employment_type") or []
    if isinstance(raw_et, list):
        job_type = ", ".join(raw_et)
    else:
        job_type = str(raw_et)
    job_type = job_type or item.get("jobType") or item.get("type") or ""

    def _first(v):
        if isinstance(v, list):
            return str(v[0]) if v else ""
        return str(v or "")

    country = _first(item.get("countries_derived"))
    parts = [p.strip() for p in _first(item.get("locations_derived")).split(",")]
    state = parts[-2] if len(parts) >= 3 else ""
    meta = _match_org(_load_org_meta(), str(company)) or {}

    return {
        "title":       title,
        "company":     company,
        "location":    location,
        "date_posted": date_posted,
        "url":         url,
        "description": description,
        "job_type":    job_type,
        "source":      item.get("_source") or "Apify",
        "date_added":  datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "job_country": country,
        "job_state":   state,
        "seniority":   "",
        "experience_years": _first(item.get("ai_experience_level")),
        "org_priority": meta.get("priority", ""),
        "org_sector":   meta.get("sector", ""),
        "org_region":   meta.get("region", ""),
        "org_hq":       meta.get("hq", ""),
        "org_size_b":   meta.get("size_b", ""),
    }


# ── CSV output ───────────────────────────────────────────────────────────────

def save_csv(jobs: list[dict]) -> None:
    with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(jobs)
    print(f"CSV saved  → {CSV_PATH}")


# ── HTML dashboard ───────────────────────────────────────────────────────────

def _stats(jobs: list[dict]) -> dict:
    companies = {}
    dates = []
    for j in jobs:
        c = j.get("firm") or j["company"]
        companies[c] = companies.get(c, 0) + 1
        if j["date_posted"]:
            dates.append(j["date_posted"])

    top_companies = sorted(companies.items(), key=lambda x: x[1], reverse=True)[:10]
    dates_sorted  = sorted(dates)
    date_min = dates_sorted[0][:10]  if dates_sorted else "N/A"
    date_max = dates_sorted[-1][:10] if dates_sorted else "N/A"
    return {
        "total":         len(jobs),
        "orgs":          len({j.get("firm") or j["company"] for j in jobs}),
        "top_companies": top_companies,
        "date_min":      date_min,
        "date_max":      date_max,
    }


# ── Seniority + sector labels ────────────────────────────────────────────────
SENIORITY_LEVELS = ["Intern / Entry", "Analyst / Associate", "Senior Associate / Manager",
                    "Director / VP / Principal", "Executive / Head"]

_SEN_EXEC = _re.compile(r"\b(chief|president|evp|executive vp|head of|managing director|general partner|managing partner|senior partner)\b")
# C-suite acronyms are often a department ("CIO Office", "Outsourced CIO", "Office of the COO"): only the job itself when no lower-level word is present
_SEN_ACRONYM = _re.compile(r"\b(cio|ceo|cfo|coo|cto|cro)\b")
_SEN_NOT_EXEC_WORDS = _re.compile(r"\b(associate|analyst|analyste|developer|engineer|director|vp|svp|manager|office|outsourced)\b")
# "Partner" is a senior title only when it is the job itself, not a function ("Business Partner") or a program ("Partnerships")
_SEN_PARTNER = _re.compile(r"\b(?<!business )(?<!strategic )(?<!client )(?<!talent )(?<!hr )(?<!people )(?<!finance )(?<!sales )(?<!solutions )partner\b")
_SEN_AVP = _re.compile(r"\b(avp|assistant vp|associate vp)\b")
_SEN_DIRECTOR = _re.compile(r"\b(director|principal|vp|svp)\b")
_SEN_SENIOR = _re.compile(r"\b(senior|sr|lead|manager|head)\b")
_SEN_JUNIOR = _re.compile(r"\b(associate|analyst|analyste|junior|entry)\b")


def seniority_label(title: str, years: str = "") -> str:
    """Best-effort seniority from the job title; falls back to Apify's years-of-experience bucket.
    'Vice President' is normalised to 'VP' first so it is never read as 'President' (Executive)."""
    t = _re.sub(r"\bvice[- ]president\b", "vp", title.lower())
    t = f" {_re.sub(r'[^a-z0-9&]+', ' ', t.replace('chief of staff', 'chiefofstaff'))} "
    if _re.search(r"\b(intern|internship|summer analyst|co op|trainee|graduate program)\b", t):
        return SENIORITY_LEVELS[0]
    if _SEN_EXEC.search(t) or _SEN_PARTNER.search(t) or (_SEN_ACRONYM.search(t) and not _SEN_NOT_EXEC_WORDS.search(t)):
        return SENIORITY_LEVELS[4]
    if _SEN_AVP.search(t):
        return SENIORITY_LEVELS[2]
    if _SEN_DIRECTOR.search(t):
        return SENIORITY_LEVELS[3]
    if _SEN_SENIOR.search(t):
        return SENIORITY_LEVELS[2]
    if _SEN_JUNIOR.search(t):
        return SENIORITY_LEVELS[1]
    return {"0-2": SENIORITY_LEVELS[0], "2-5": SENIORITY_LEVELS[1],
            "5-10": SENIORITY_LEVELS[2], "10+": SENIORITY_LEVELS[3]}.get((years or "").strip(), "Not specified")


_SECTOR_BY_NAME = [
    ("Pension / Retirement", [r"pension", r"retirement", r"ncpers", r"teachers", r"public employees"]),
    ("Endowment / Foundation", [r"endowment", r"foundation", r"university", r"college", r"utimco"]),
    ("Family Office", [r"family office"]),
    ("Sovereign Wealth", [r"sovereign", r"investment authority", r"\bgic\b", r"mubadala", r"temasek"]),
    ("Insurance", [r"insurance", r"assurance"]),
    ("Secondaries", [r"\bcoller\b", r"landmark partners", r"lexington partners", r"harbourvest", r"pantheon", r"strategic partners"]),
]
_SECTOR_BY_TEXT = [
    ("Real Estate", [r"real estate", r"\breit\b"]),
    ("Private Credit", [r"private credit", r"direct lending"]),
    ("Infrastructure", [r"infrastructure"]),
    ("Venture Capital", [r"venture"]),
    ("Private Equity", [r"private equity", r"buyout"]),
    ("Hedge Fund", [r"hedge fund", r"absolute return"]),
]
_SECTOR_OVERRIDES = None

def _load_sector_overrides() -> dict:
    """data/sector_overrides.csv: company,sector — hand-editable; wins over inference."""
    global _SECTOR_OVERRIDES
    if _SECTOR_OVERRIDES is None:
        _SECTOR_OVERRIDES = {}
        path = pathlib.Path(__file__).parent / "data" / "sector_overrides.csv"
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    if r.get("company") and r.get("sector"):
                        _SECTOR_OVERRIDES[r["company"].strip().lower()] = r["sector"].strip()
        except FileNotFoundError:
            pass
    return _SECTOR_OVERRIDES


def sector_label(j: dict) -> str:
    """Sector / asset class: orgs.csv value, then hand-edited overrides, then inference from name, then title/description."""
    if j.get("org_sector"):
        return j["org_sector"]
    company = j.get("company", "").strip().lower()
    if company in _load_sector_overrides():
        return _load_sector_overrides()[company]
    for label, pats in _SECTOR_BY_NAME:
        if any(_re.search(p, company) for p in pats):
            return label
    text = f"{j.get('title', '')} {j.get('description', '')}".lower()
    for label, pats in _SECTOR_BY_TEXT:
        if any(_re.search(p, text) for p in pats):
            return label
    return "Not classified"


# ── Location -> metro area (data/metros.csv) ────────────────────────────────
_US_STATES = {"alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co",
    "connecticut": "ct", "delaware": "de", "district of columbia": "dc", "florida": "fl", "georgia": "ga", "hawaii": "hi",
    "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
    "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn", "mississippi": "ms",
    "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv", "new hampshire": "nh", "new jersey": "nj",
    "new mexico": "nm", "new york": "ny", "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok",
    "oregon": "or", "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc", "south dakota": "sd",
    "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa",
    "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy"}
_CA_PROVINCES = {"alberta": "ab", "british columbia": "bc", "manitoba": "mb", "new brunswick": "nb",
    "newfoundland and labrador": "nl", "nova scotia": "ns", "ontario": "on", "prince edward island": "pe",
    "quebec": "qc", "québec": "qc", "saskatchewan": "sk"}
_STATE_LOOKUP = {}
for _full, _ab in _US_STATES.items():
    _STATE_LOOKUP[_full] = (_full, "us"); _STATE_LOOKUP[_ab] = (_full, "us")
for _full, _ab in _CA_PROVINCES.items():
    _STATE_LOOKUP[_full] = (_full, "ca"); _STATE_LOOKUP[_ab] = (_full, "ca")
_METROS = None


def _load_metros() -> dict:
    """(city, state) lowercase -> metro name, from data/metros.csv."""
    global _METROS
    if _METROS is None:
        _METROS = {}
        path = pathlib.Path(__file__).parent / "data" / "metros.csv"
        try:
            with open(path, newline="", encoding="utf-8") as f:
                lines = [l for l in f if not l.startswith("#")]
            for r in csv.DictReader(lines):
                st = _STATE_LOOKUP.get((r.get("state") or "").strip().lower())
                if st and r.get("city") and r.get("metro"):
                    _METROS[(r["city"].strip().lower(), st[0])] = r["metro"].strip()
        except FileNotFoundError:
            pass
    return _METROS


def metro_label(location: str) -> str:
    """'Cambridge, Massachusetts, United States' -> 'Boston'. Unlisted places fall back to 'Other US' /
    'Other Canada'; no usable location -> 'Remote / Unknown'."""
    parts = [p.strip() for p in (location or "").split(",") if p.strip() and p.strip().lower() != "n/a"]
    country = ""
    if parts and parts[-1].lower() in ("united states", "usa", "us", "u.s.", "canada"):
        country = "ca" if parts.pop().lower() == "canada" else "us"
    state = ""
    if parts and parts[-1].lower() in _STATE_LOOKUP:
        state, st_country = _STATE_LOOKUP[parts.pop().lower()]
        country = country or st_country
    city = parts[-1].lower() if parts else ""
    if state and city and (city, state) in _load_metros():
        return _load_metros()[(city, state)]
    return {"us": "Other US", "ca": "Other Canada"}.get(country, "Remote / Unknown")


def enrich(j: dict) -> dict:
    """Fill seniority and sector labels (also repairs older CSV rows that lack them)."""
    cur = (j.get("seniority") or "").strip()
    if cur and cur[0].isdigit():            # older rows stored the raw Apify bucket here
        j["experience_years"], cur = cur, ""
    if cur not in SENIORITY_LEVELS and cur != "Not specified":
        j["seniority"] = seniority_label(j.get("title", ""), j.get("experience_years", ""))
    j["org_sector"] = sector_label(j)
    j["metro"] = metro_label(j.get("location", ""))
    j["firm"] = firm_name(j.get("company", ""))   # display only; the CSV keeps the feed's company name
    j["function"] = function_label(j.get("title", ""))   # display only (Function filter); recomputed every run
    return j


FEATURED_PREVIEW = 8   # tiles in the strip under the tabs; the Featured Positions tab lists every pick


def _norm_url(u: str) -> str:
    return (u or "").strip().lower().rstrip("/")


def load_fram_picks() -> list[tuple[str, str]]:
    """data/fram_selections.csv (url,comment) in file order: the Featured Positions. The comment is an optional internal note
    (not shown publicly); duplicates keep the first."""
    path = pathlib.Path(__file__).parent / "data" / "fram_selections.csv"
    out, seen = [], set()
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                u, c = (r.get("url") or "").strip(), " ".join((r.get("comment") or "").split())
                if u and _norm_url(u) not in seen:
                    seen.add(_norm_url(u)); out.append((u, c))
    except FileNotFoundError:
        pass
    return out


def fram_picks_for(jobs: list[dict]) -> list[dict]:
    """Featured picks that are still on the (public) board, in file order (no limit). A hidden or expired role is not in `jobs`, so it drops off."""
    by_url = {_norm_url(j.get("url")): j for j in jobs if j.get("url")}
    picks = []
    for u, c in load_fram_picks():
        j = by_url.get(_norm_url(u))
        if j:
            picks.append({"job": j, "blurb": c})
    return picks


_FIRM_LOGOS = None
_ATS_HOST_WORDS = ("myworkdayjobs", "greenhouse", "lever.co", "ashbyhq", "smartrecruiters", "icims", "workable", "jobvite", "taleo",
                   "successfactors", "oraclecloud", "ultipro", "adp.com", "paylocity", "paycom", "paycor", "bamboohr", "recruitee", "dayforce",
                   "eightfold", "avature", "jazzhr", "applytojob", "breezy", "rippling", "linkedin", "indeed", "ziprecruiter", "phenom",
                   "brassring", "csod", "pageuppeople", "harri.com", "google.com", "noviams")


def _load_firm_logos() -> dict:
    """data/firm_logos.csv: firm display name (lowercase) -> website domain, for Featured Positions logos."""
    global _FIRM_LOGOS
    if _FIRM_LOGOS is None:
        _FIRM_LOGOS = {}
        path = pathlib.Path(__file__).parent / "data" / "firm_logos.csv"
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(l for l in f if not l.lstrip().startswith("#")):
                    firm, dom = (r.get("firm") or "").strip(), (r.get("domain") or "").strip().lower()
                    if firm and dom:
                        _FIRM_LOGOS[firm.lower()] = dom.removeprefix("https://").removeprefix("http://").removeprefix("www.").split("/")[0]
        except FileNotFoundError:
            pass
    return _FIRM_LOGOS


def logo_domain(j: dict) -> str:
    """Website to take the firm's logo from: data/firm_logos.csv, else the firm's `domain` in data/orgs.csv, else the
    host of its own careers site (not a job-board host such as Workday or Greenhouse). '' when unknown."""
    firm = (j.get("firm") or j.get("company") or "").strip()
    d = _load_firm_logos().get(firm.lower())
    if d:
        return d
    meta = _load_org_meta()
    r = meta.get(firm.lower()) or _match_org(meta, firm.lower())
    d = ((r or {}).get("domain") or "").strip().lower()
    if d:
        return d.removeprefix("www.")
    from urllib.parse import urlparse
    host = (urlparse(j.get("url") or "").hostname or "").lower()
    if host and not any(a in host for a in _ATS_HOST_WORDS):
        return host.removeprefix("www.").removeprefix("careers.").removeprefix("jobs.").removeprefix("career.")
    return ""


def _logo_html(j: dict, cls: str = "logo") -> str:
    """The firm's logo (its website icon, via Google's icon service, 128px). If the image can't load, or the website is
    unknown, the box shows the firm's initial instead."""
    firm = j.get("firm") or j.get("company") or ""
    initial = next((ch for ch in firm if ch.isalnum()), "·").upper()
    d = logo_domain(j)
    img = (f'<img src="https://www.google.com/s2/favicons?domain={escape(d)}&amp;sz=128" alt="" loading="lazy" '
           f'referrerpolicy="no-referrer" onerror="this.remove()">') if d else ""
    return f'<span class="{cls}" data-initial="{escape(initial)}" aria-hidden="true">{img}</span>'


def _featured_strip_html(picks: list[dict]) -> str:
    """Featured Positions preview under the tabs: up to FEATURED_PREVIEW tiles left to right, then 'View all'."""
    if not picks:
        return ""
    tiles = []
    for p in picks[:FEATURED_PREVIEW]:
        j = p["job"]
        firm = j.get("firm") or j["company"]
        fn = j.get("function") or function_label(j.get("title", ""))
        senior = j.get("seniority") or ""
        tags = "".join(f'<span class="tag">{escape(t)}</span>' for t in (j.get("org_sector") if j.get("org_sector") not in ("", None, "Not classified") else "",
                                                                         senior if senior not in ("", "Not specified") else "",
                                                                         fn if fn != "Investment" else "") if t)
        loc = short_location(j.get("location", ""))
        tiles.append(
            f'<div class="feat-tile">'
            + _logo_html(j) +
            f'<a class="t" href="{escape(j["url"])}" target="_blank" rel="noopener">{escape(j["title"])}</a><span class="f">{escape(firm)}</span>'
            + (f'<span class="l">{_PIN_SVG}{escape(loc)}</span>' if loc else "")
            + f'<span class="tags">{tags}</span>'
            # placeholder for a future enquiry flow: no action yet
            + f'<button type="button" class="feat-inquire" data-title="{escape(j["title"])}" data-firm="{escape(firm)}" '
              f'aria-label="Inquire about {escape(j["title"])} at {escape(firm)}">Inquire</button></div>')
    if len(picks) > FEATURED_PREVIEW:
        tiles.append(f'<button type="button" class="feat-tile feat-more" data-goto="featured">View all {len(picks)}<br>featured positions &rarr;</button>')
    return ('<section id="featStrip" aria-label="Featured Positions">'
            '<div class="feat-head"><h3><span class="feat-star" aria-hidden="true">&#9733;</span> Featured Positions'
            '<span class="sub">Hand-picked by the iConnections and Fram teams</span></h3>'
            f'<button type="button" class="feat-all" data-goto="featured">View all {len(picks)} &rarr;</button></div>'
            f'<div class="feat-row">{"".join(tiles)}</div></section>')


_SIDES = None


def _load_sides() -> dict:
    """data/sector_side.csv: sector or company name -> LP (allocator) / GP (manager)."""
    global _SIDES
    if _SIDES is None:
        _SIDES = {}
        path = pathlib.Path(__file__).parent / "data" / "sector_side.csv"
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(l for l in f if not l.lstrip().startswith("#")):
                    k, v = (r.get("key") or "").strip().lower(), (r.get("side") or "").strip().upper()
                    if k and v in ("LP", "GP"):
                        _SIDES[k] = v
        except FileNotFoundError:
            pass
    return _SIDES


def side_for(j: dict) -> str:
    """'LP' (allocator), 'GP' (direct manager) or '' (unknown: only shown under All). Company rows win over sector rows."""
    m = _load_sides()
    return m.get((j.get("company") or "").strip().lower()) or m.get((j.get("org_sector") or "").strip().lower()) or ""


_COUNTRY_TAIL = _re.compile(r",?\s*(United States of America|United States|USA|US|Canada)\s*$", _re.I)


def short_location(loc: str) -> str:
    """'New York, New York, United States' -> 'New York, New York'; 'A; B; C' -> 'A +2'."""
    parts = [p.strip() for p in (loc or "").split(";") if p.strip()]
    if not parts:
        return ""
    first = parts[0]
    trimmed = _COUNTRY_TAIL.sub("", first).strip(" ,")
    first = trimmed or first
    return first + (f" +{len(parts) - 1}" if len(parts) > 1 else "")


_PIN_SVG = ('<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true">'
            '<path d="M12 21s-7-6.2-7-11.5a7 7 0 0 1 14 0C19 14.8 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.5"/></svg>')


def _date_label(d: str) -> str:
    """'2026-11-20' -> 'Posted Nov 20, 2026' for the job cards; the raw date stays in data-sort / data-date."""
    try:
        return "Posted " + datetime.strptime(d, "%Y-%m-%d").strftime("%b %-d, %Y")
    except ValueError:
        return ""


def _date_cell(d: str) -> str:
    """'Posted Nov 20, 2026' in cards; the list hides the 'Posted' word (its column header says it)."""
    lab = _date_label(d)
    return f'<span class="dp">Posted </span>{escape(lab[7:])}' if lab else ""


def _rows_html(jobs: list[dict], fram_urls: set | None = None) -> str:
    rows = []
    now = datetime.now(timezone.utc).date()
    for j in jobs:
        # Recency badge
        raw_date = j["date_posted"][:10] if j["date_posted"] else ""
        age_class = "old"
        if raw_date:
            try:
                posted = datetime.strptime(raw_date, "%Y-%m-%d").date()
                delta  = (now - posted).days
                if delta <= 7:
                    age_class = "fresh"
                elif delta <= 30:
                    age_class = "recent"
            except ValueError:
                pass

        url = escape(j["url"])
        title_cell = (
            f'<a href="{url}" target="_blank" rel="noopener">{escape(j["title"])}</a>'
            if url else escape(j["title"])
        )
        desc = escape(j["description"])
        source = escape(j.get("source") or "")
        sector = j.get("org_sector") or ""
        senior = j.get("seniority") or ""
        firm = j.get("firm") or firm_name(j["company"])
        tags = "".join(
            f'<span class="tag">{escape(t)}</span>'
            for t in (sector if sector != "Not classified" else "", senior if senior != "Not specified" else "")
            if t
        )
        loc = short_location(j["location"])
        loc_tag = (f'<span class="tag loc" title="{escape(j["location"])}">{_PIN_SVG}{escape(loc)}</span>' if loc else "")
        is_pick = _norm_url(j.get("url")) in (fram_urls or ())
        pick_tag = '<span class="tag pick">Featured</span>' if is_pick else ""
        fn = j.get("function") or function_label(j.get("title", ""))
        fn_tag = f'<span class="tag fn">{escape(fn)}</span>' if fn != "Investment" else ""
        rows.append(
            f'<tr class="age-{age_class}" data-company="{escape(firm)}" data-metro="{escape(j.get("metro") or "")}" '
            f'data-seniority="{escape(senior)}" data-sector="{escape(sector)}" data-function="{escape(fn)}" data-side="{side_for(j)}" data-date="{escape(raw_date)}" data-fram="{1 if is_pick else 0}">'
            f'<td data-sort="{escape(j["title"])}" title="{escape(j["title"])}">{title_cell}</td>'
            f'<td title="{escape(firm)}">{escape(firm)}</td>'
            f'<td data-sort="{escape(loc)}">{loc_tag}{pick_tag}{fn_tag}{tags}</td>'
            f'<td data-sort="{escape(raw_date)}">{_date_cell(raw_date)}</td>'
            f'<td data-sort="{escape(senior)}">{escape(senior if senior != "Not specified" else "")}</td>'
            f'<td data-sort="{escape(sector)}">{escape(sector if sector != "Not classified" else "")}</td>'
            + (f'<td class="logo-cell">{_logo_html(j)}</td>'
               f'<td class="inq-cell"><button type="button" class="feat-inquire" data-title="{escape(j["title"])}" data-firm="{escape(firm)}" '
               f'aria-label="Inquire about {escape(j["title"])} at {escape(firm)}">Inquire</button></td>' if is_pick else "") +
            f'</tr>'
        )
    return "\n".join(rows)


def _top_companies_html(top: list[tuple]) -> str:
    items = "".join(
        f'<button type="button" class="company-chip" data-firm="{escape(c)}" title="Show roles at {escape(c)}"><span class="chip-name">{escape(c)}</span>'
        f'<span class="chip-count">{n}</span></button>'
        for c, n in top
    )
    return items


def _firm_aliases(jobs: list[dict]) -> dict:
    """firm display name -> its other names from data/orgs.csv (search_term + aliases), for the Ask box ('carlyle', 'cppib')."""
    by_org: dict = {}
    for key, r in _load_org_meta().items():
        by_org.setdefault((r.get("org_name") or "").strip(), set()).add(key)
    meta = _load_org_meta()
    out = {}
    for f in sorted({j.get("firm") or j["company"] for j in jobs}):
        r = meta.get(f.lower()) or _match_org(meta, f.lower())   # firms shown under a feed name ('CPP Investments | Investissements RPC')
        org = (r or {}).get("org_name", f).strip() if r else f
        extra = sorted(k for k in by_org.get(org, set()) | by_org.get(f, set()) | ({org.lower()} if org != f else set()) if k and k != f.lower())
        if extra:
            out[f] = extra
    return out


def generate_html(jobs: list[dict]) -> None:
    stats    = _stats(jobs)
    firm_aliases_json = json.dumps(_firm_aliases(jobs), ensure_ascii=False).replace("</", "<\\/")
    functions_json = json.dumps(FUNCTIONS)
    fram     = fram_picks_for(jobs)
    by_firm  = sorted(jobs, key=lambda j: (j.get("firm") or j["company"]).lower())
    by_date  = sorted(by_firm, key=lambda j: (j.get("date_posted") or "")[:10], reverse=True)   # newest first, then company A-Z; undated last
    rows     = _rows_html(by_date, {_norm_url(p["job"]["url"]) for p in fram})
    fram_html = _featured_strip_html(fram)
    featured_n = len(fram)
    updated  = datetime.now().strftime("%B %d, %Y at %I:%M %p")
    updated_day = datetime.now().strftime("%B %d, %Y")   # banner shows the date only

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Alternative Investment Jobs — FRAM Partners</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&family=Manrope:wght@500;600;700;800&display=swap" rel="stylesheet">
<style>
  /* ── iConnections × FRAM design: aubergine + violet, DM Sans body, Manrope headlines ── */
  :root {{
    --ink:        #252236;
    --ink-2:      #5b5266;
    --muted:      #868292;
    --purple:     #7545bf;
    --purple-dk:  #5e349f;
    --purple-50:  #f7f2ff;
    --purple-100: #f0eafa;
    --purple-200: #e6d8f4;
    --line:       #e9e6ee;
    --bg:         #f8f8fb;
    --white:      #ffffff;
    --tag-bg:     #f7f5f9;
    --tag-fg:     #7d7189;
    --deep:       #1c142b;
    --deep-2:     #312040;
    --glow:       #5c327c;
    --new:        #2f8a57;
    --font-display: "Manrope", "DM Sans", system-ui, sans-serif;
    --font-body:    "DM Sans", system-ui, sans-serif;
    /* older names still used below */
    --navy: var(--ink); --border: var(--line); --cream: var(--tag-bg);
  }}

  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: var(--font-body); background: var(--bg); color: var(--ink); min-height: 100vh; font-size: 14px; -webkit-font-smoothing: antialiased; }}
  a {{ color: var(--purple); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  button, input {{ font-family: inherit; }}
  :focus-visible {{ outline: 2px solid var(--purple); outline-offset: 2px; }}

  /* ── Top bar ── */
  header {{ background: var(--deep); color: #fff; padding: 0 2.4rem; border-bottom: 1px solid #2c2140; }}
  .header-inner {{ max-width: 1560px; margin: 0 auto; height: 64px; display: flex; align-items: center; gap: 1.2rem; }}
  .header-inner .logo-fram {{ height: 22px; display: block; }}
  .header-inner .divider {{ width: 1px; height: 20px; background: rgba(255,255,255,.22); }}
  .header-inner .logo-ic {{ height: 19px; display: block; }}
  .header-inner .dash-link {{ font-size: .78rem; font-weight: 600; color: #fff; background: rgba(255,255,255,.08); border: 1px solid rgba(255,255,255,.25);
                              border-radius: 999px; padding: .42rem .95rem; }}
  .header-inner .dash-link:hover {{ background: rgba(255,255,255,.16); text-decoration: none; }}
  .header-inner .crumb {{ margin-left: auto; font-size: .72rem; letter-spacing: .16em; text-transform: uppercase; color: rgba(255,255,255,.62); font-weight: 600;
                          border: 1px solid rgba(255,255,255,.18); border-radius: 999px; padding: .38rem .8rem; }}

  .page {{ max-width: 1560px; margin: 0 auto; padding: 1.9rem 2.4rem 3rem; }}

  /* ── Hero ── */
  .hero {{ position: relative; overflow: hidden; border-radius: 14px; color: #fff; padding: 2.1rem 2.2rem 1.5rem;
           background: radial-gradient(ellipse at 88% 100%, var(--glow) 0, rgba(0,0,0,0) 58%), linear-gradient(110deg, var(--deep), var(--deep-2));
           display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); grid-template-areas: "main stats" "updated powered"; column-gap: 3rem; row-gap: 1.6rem; }}
  .hero::after {{ content: ""; position: absolute; right: -120px; top: -160px; width: 520px; height: 520px; border-radius: 50%;
                  border: 1px solid rgba(255,255,255,.06); box-shadow: 0 0 0 60px rgba(255,255,255,.015), 0 0 0 130px rgba(255,255,255,.012); pointer-events: none; }}
  .hero > * {{ position: relative; z-index: 1; }}
  .hero-main {{ grid-area: main; align-self: center; }}
  .eyebrow {{ font-size: .68rem; font-weight: 700; letter-spacing: .17em; text-transform: uppercase; color: #b9a7d6; }}
  .hero h1 {{ font-family: var(--font-display); font-weight: 600; font-size: clamp(1.7rem, 3.2vw, 2.35rem); line-height: 1.12; letter-spacing: -.035em; margin: .7rem 0 .65rem; }}
  .hero p {{ color: rgba(255,255,255,.74); font-size: .9rem; line-height: 1.6; max-width: 560px; }}
  /* stats: a vertical list on the right, number then label */
  .hero-stats {{ grid-area: stats; align-self: center; justify-self: start; margin-left: clamp(1rem, 4vw, 5rem); display: flex; flex-direction: column; gap: .9rem; min-width: 230px;
                 border-left: 1px solid rgba(255,255,255,.16); padding-left: 1.8rem; }}
  .hero-stats div {{ display: flex; flex-direction: row-reverse; justify-content: flex-end; align-items: baseline; gap: .7rem; }}
  .hero-stats dd {{ font-family: var(--font-display); font-size: 1.6rem; font-weight: 700; letter-spacing: -.02em; line-height: 1; min-width: 3.2rem; }}
  .hero-stats dt {{ font-size: .74rem; color: rgba(255,255,255,.62); letter-spacing: .03em; }}
  .hero-updated {{ grid-area: updated; align-self: end; font-size: .72rem; color: rgba(255,255,255,.55); letter-spacing: .03em; }}
  .hero-powered {{ grid-area: powered; align-self: end; justify-self: end; display: flex; align-items: center; gap: .7rem; }}
  .hero-powered span {{ font-size: .6rem; letter-spacing: .16em; text-transform: uppercase; color: rgba(255,255,255,.55); font-weight: 600; }}
  .hero-powered img {{ height: 24px; display: block; }}

  /* ── Board + sidebar ── */
  .layout {{ display: grid; grid-template-columns: minmax(0, 1fr) 290px; gap: 1.6rem; margin-top: 1.75rem; align-items: start; }}
  body.dir-view .layout, body.feat-view .layout, .layout:not(:has(#featStrip)) {{ grid-template-columns: minmax(0, 1fr); }}
  body.dir-view .side, body.feat-view .side {{ display: none; }}
  .board {{ min-width: 0; }}
  .side {{ display: flex; flex-direction: column; gap: 1rem; }}
  /* Featured Positions in the right column: tiles stacked top to bottom */
  .side #featStrip {{ margin: 0; }}
  .side .feat-head {{ flex-direction: column; align-items: flex-start; gap: .15rem; }}
  .side .feat-head .sub {{ display: block; margin: .15rem 0 0; }}
  .side .feat-row {{ flex-direction: column; overflow: visible; padding: 0; gap: .7rem; }}
  .side .feat-tile {{ flex: none; width: 100%; }}
  .side .feat-more {{ min-height: 0; padding: .8rem; }}
  .side-card {{ background: var(--white); border: 1px solid var(--line); border-radius: 10px; padding: 1.3rem 1.35rem; }}
  .side-card h3 {{ font-family: var(--font-display); font-size: .98rem; font-weight: 700; letter-spacing: -.01em; margin-bottom: .2rem; }}
  .side-card .sub {{ font-size: .76rem; color: var(--muted); margin-bottom: .9rem; line-height: 1.5; }}

  /* ── Jobs / Organization Directory tabs ── */
  .view-tabs {{ display: flex; gap: 1.8rem; border-bottom: 1px solid var(--line); margin-bottom: 1.1rem; }}
  .view-tab {{ display: inline-flex; align-items: center; gap: .5rem; padding: 0 0 .85rem; border: 0; border-bottom: 2px solid transparent; margin-bottom: -1px;
               background: none; font-size: .86rem; font-weight: 600; color: var(--muted); cursor: pointer; }}
  .view-tab:hover {{ color: var(--ink); }}
  .view-tab.active {{ color: var(--purple); border-bottom-color: var(--purple); font-weight: 700; }}
  .view-tab .badge {{ font-size: .68rem; font-weight: 600; background: var(--tag-bg); color: var(--tag-fg); border-radius: 5px; padding: .12rem .42rem; }}
  .view-tab.active .badge {{ background: var(--purple-100); color: var(--purple); }}
  body.dir-view .table-wrap, body.dir-view #pager, body.dir-view #dateToggle {{ display: none !important; }}

  /* ── Filter panel ── */
  .panel {{ background: var(--white); border: 1px solid var(--line); border-radius: 10px; }}
  .pill-row {{ display: flex; gap: .4rem; flex-wrap: nowrap; align-items: center; padding: 1rem 1.2rem .15rem; overflow-x: auto; scrollbar-width: none; }}
  .pill-row::-webkit-scrollbar {{ display: none; }}
  .pill-row > * {{ flex-shrink: 0; }}
  .pill-row.mid {{ padding-top: .6rem; }}
  .pill-row.second {{ padding-top: .6rem; padding-bottom: 1rem; }}
  .pill-label {{ font-size: .64rem; text-transform: uppercase; letter-spacing: .16em; color: var(--muted); font-weight: 700; width: 4.2rem; flex-shrink: 0; }}
  .pill {{ padding: .42rem .72rem; border: 1px solid var(--line); background: var(--white); color: var(--ink-2); font-size: .78rem; font-weight: 500; white-space: nowrap;
           cursor: pointer; border-radius: 7px; transition: border-color .12s, background .12s; }}
  .pill:hover {{ border-color: #cdbfe3; color: var(--ink); }}
  .pill.active {{ background: var(--purple-100); color: var(--purple); border-color: #d6c4f0; font-weight: 700; }}
  .pill .n {{ opacity: .65; margin-left: .25rem; font-size: .7rem; font-weight: 500; }}
  #sidePills {{ display: inline-flex; align-items: center; gap: .5rem; }}
  #sidePills .pill-label {{ width: auto; margin-left: .3rem; }}
  .seg {{ display: inline-flex; background: var(--purple-50); border: 1px solid #ece3f6; border-radius: 8px; padding: 3px; gap: 2px; }}
  .seg .pill {{ border-color: transparent; background: none; padding: .36rem .75rem; border-radius: 5px; }}
  .seg .pill.active {{ background: var(--white); border-color: #e2d6f2; box-shadow: 0 1px 2px rgba(37,34,54,.06); }}
  .fram-key {{ font-size: .9em; margin-right: .15rem; }}

  .table-toolbar {{ display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: .8rem;
                    padding: .95rem 1.2rem; }}
  .table-toolbar h2 {{ font-family: var(--font-display); font-size: 1.02rem; font-weight: 700; letter-spacing: -.015em; }}
  /* ── Ask box: plain-English search under "All Roles" ── */
  .ask {{ padding: 0 1.2rem 1.15rem; }}
  .ask-box {{ display: flex; align-items: center; gap: .65rem; background: linear-gradient(140deg, var(--purple-50), var(--white) 70%); border: 1.5px solid var(--purple-200);
              border-radius: 12px; padding: .4rem .4rem .4rem 1rem; box-shadow: 0 6px 18px rgba(117,69,191,.08); transition: border-color .12s, box-shadow .12s; }}
  .ask-box:focus-within {{ border-color: var(--purple); box-shadow: 0 0 0 4px var(--purple-100), 0 6px 18px rgba(117,69,191,.10); }}
  .ask-icon {{ color: var(--purple); display: flex; flex-shrink: 0; }}
  #searchBox {{ flex: 1; min-width: 0; border: 0; background: transparent; font-size: .98rem; padding: .78rem 0; outline: none; color: var(--ink); }}
  #searchBox::placeholder {{ color: #9b93a8; }}
  #searchBox::-webkit-search-cancel-button {{ cursor: pointer; }}
  .ask-go {{ flex-shrink: 0; background: var(--purple); color: #fff; border: 0; border-radius: 8px; padding: .75rem 1.15rem; font-size: .84rem; font-weight: 600; cursor: pointer; }}
  .ask-go:hover {{ background: var(--purple-dk); }}
  .ask-suggest {{ display: flex; gap: .4rem; flex-wrap: wrap; align-items: center; margin-top: .75rem; }}
  .ask-suggest .lbl {{ font-size: .66rem; text-transform: uppercase; letter-spacing: .14em; font-weight: 700; color: var(--muted); margin-right: .25rem; }}
  .ask-suggest button {{ border: 1px solid var(--line); background: var(--white); color: var(--ink-2); border-radius: 999px; padding: .34rem .78rem; font-size: .74rem; cursor: pointer; }}
  .ask-suggest button:hover {{ border-color: #d6c4f0; color: var(--purple); background: var(--purple-50); }}
  .ask-reply {{ display: flex; flex-direction: column; gap: .45rem; margin-top: .85rem; }}
  .ask-reply[hidden], .ask-suggest[hidden] {{ display: none; }}
  .ask-q {{ align-self: flex-end; max-width: 85%; background: var(--purple); color: #fff; border-radius: 12px 12px 3px 12px; padding: .5rem .85rem; font-size: .82rem; }}
  .ask-a {{ align-self: flex-start; max-width: 92%; display: flex; gap: .55rem; align-items: flex-start; background: var(--tag-bg); color: var(--ink); border-radius: 12px 12px 12px 3px;
            padding: .6rem .9rem; font-size: .82rem; line-height: 1.55; }}
  .ask-a .dot {{ color: var(--purple); flex-shrink: 0; }}
  .ask-a b {{ color: var(--purple); }}
  .ask-a .undo {{ color: var(--purple); font-weight: 600; cursor: pointer; background: none; border: 0; font-size: inherit; padding: 0; margin-left: .2rem; }}
  .ask-a .undo:hover {{ text-decoration: underline; }}

  .filter-bar {{ display: flex; gap: .5rem; flex-wrap: wrap; align-items: center; padding: .85rem 1.2rem; border-top: 1px solid var(--line);
                 background: #fcfbfd; border-radius: 0 0 10px 10px; }}
  .ms {{ position: relative; }}
  .ms-btn {{ padding: .5rem .85rem; border: 1px solid var(--line); background: var(--white); color: var(--ink-2); font-size: .78rem; font-weight: 500;
             cursor: pointer; border-radius: 7px; }}
  .ms-btn:hover {{ border-color: #cdbfe3; color: var(--ink); }}
  .ms-btn.active {{ background: var(--purple-100); color: var(--purple); border-color: #d6c4f0; font-weight: 700; }}
  .new-star {{ color: var(--new); }}   /* green star (PR #52) */
  #newJobsBtn {{ border-color: #d6c4f0; color: var(--purple); font-weight: 700; }}
  #newJobsBtn.active {{ background: var(--purple); border-color: var(--purple); color: #fff; }}
  .ms-btn.active .new-star {{ color: #86efac; }}
  .ms-panel {{ display: none; position: absolute; z-index: 20; top: calc(100% + 6px); left: 0; min-width: 240px; max-width: 320px; background: var(--white);
               border: 1px solid var(--line); border-radius: 10px; box-shadow: 0 14px 34px rgba(37,34,54,.14); overflow: hidden; }}
  .ms.open .ms-panel {{ display: block; }}
  .ms-search {{ width: 100%; padding: .65rem .85rem; border: 0; border-bottom: 1px solid var(--line); font-size: .8rem; outline: none; }}
  .ms-list {{ max-height: 260px; overflow-y: auto; padding: .3rem 0; }}
  .ms-opt {{ display: flex; gap: .55rem; align-items: center; padding: .4rem .9rem; font-size: .8rem; cursor: pointer; color: var(--ink-2); }}
  .ms-opt:hover {{ background: var(--purple-50); }}
  .ms-opt input {{ accent-color: var(--purple); }}
  .ms-foot {{ padding: .55rem .9rem; border-top: 1px solid var(--line); font-size: .74rem; }}
  .ms-foot a {{ color: var(--purple); cursor: pointer; font-weight: 600; }}
  #dateToggle {{ padding: .5rem .85rem; border: 1px solid var(--line); background: var(--white); color: var(--ink-2); font-size: .78rem; font-weight: 500;
                 cursor: pointer; border-radius: 7px; margin-left: auto; }}
  #dateToggle.active {{ background: var(--purple-100); color: var(--purple); border-color: #d6c4f0; font-weight: 700; }}

  .result-line {{ display: flex; gap: .45rem; flex-wrap: wrap; align-items: center; padding: 1.05rem .1rem .7rem; font-size: .76rem; color: var(--muted); }}
  .result-line .count {{ font-weight: 600; color: var(--ink-2); margin-right: .35rem; }}
  .fchip {{ display: inline-flex; align-items: center; gap: .4rem; padding: .22rem .3rem .22rem .65rem; border: 1px solid #d6c4f0; border-radius: 6px;
            font-size: .74rem; background: var(--purple-50); color: var(--purple); font-weight: 600; }}
  .fchip button {{ border: 0; background: none; color: var(--purple); width: 16px; height: 16px; border-radius: 4px; font-size: .68rem; line-height: 1; cursor: pointer; }}
  .fchip button:hover {{ background: var(--purple-100); }}
  #clearAll {{ font-size: .74rem; color: var(--purple); cursor: pointer; background: none; border: 0; font-weight: 600; margin-left: .2rem; }}
  #clearAll:hover {{ text-decoration: underline; }}

  /* ── Job cards (the table keeps its rows/cells, so sorting and filtering work unchanged) ── */
  .table-wrap {{ position: relative; }}
  #jobsTable, #jobsTable thead, #jobsTable tbody {{ display: block; width: 100%; }}
  #jobsTable thead {{ position: absolute; top: -2.2rem; right: 0; width: auto; }}
  #jobsTable thead tr {{ display: flex; align-items: center; gap: .15rem; font-size: .72rem; color: var(--muted); }}
  #jobsTable thead tr::before {{ content: "Sort"; margin-right: .3rem; }}
  th {{ font-weight: 500; font-size: .72rem; padding: .2rem .45rem; border-radius: 5px; cursor: pointer; user-select: none; white-space: nowrap; color: var(--ink-2); }}
  th:hover {{ background: var(--purple-50); color: var(--purple); }}
  th.asc, th.desc {{ color: var(--purple); font-weight: 700; background: var(--purple-50); }}
  th .sort-icon {{ font-size: .6rem; }}
  th.asc .sort-icon::after  {{ content: "↑"; }}
  th.desc .sort-icon::after {{ content: "↓"; }}
  #jobsTable.hide-date th[data-col="3"] {{ display: none; }}

  #jobsTable #tableBody {{ display: flex; flex-direction: column; gap: .7rem; }}
  #tableBody tr {{ display: grid; grid-template-columns: minmax(0, 1fr) auto; grid-template-areas: "title date" "firm date" "tags tags";
                   column-gap: 1rem; row-gap: .1rem; align-items: start; background: var(--white); border: 1px solid var(--line); border-radius: 10px;
                   padding: 1.15rem 1.3rem 1.1rem; transition: border-color .12s, box-shadow .12s; }}
  #tableBody tr:hover {{ border-color: #d9cbee; box-shadow: 0 6px 20px rgba(37,34,54,.06); }}
  #tableBody td {{ display: block; padding: 0; border: 0; min-width: 0; }}
  #tableBody td:nth-child(1) {{ grid-area: title; font-family: var(--font-display); font-weight: 700; font-size: .98rem; letter-spacing: -.015em; line-height: 1.35; }}
  #tableBody td:nth-child(1) a {{ color: var(--ink); }}
  #tableBody tr:hover td:nth-child(1) a {{ color: var(--purple); }}
  #tableBody td:nth-child(2) {{ grid-area: firm; font-size: .82rem; color: var(--ink-2); }}
  #tableBody td:nth-child(3) {{ grid-area: tags; display: flex; gap: .4rem; flex-wrap: wrap; margin-top: .75rem; }}
  #tableBody td:nth-child(4) {{ grid-area: date; font-size: .74rem; color: var(--muted); white-space: nowrap; padding-top: .2rem; }}
  #tableBody td[colspan] {{ grid-column: 1 / -1; }}
  #jobsTable.hide-date td:nth-child(4) {{ display: none; }}
  /* cards: seniority and sector stay as tags in the card; their own cells and sort buttons are list-only */
  #jobsTable:not(.list) td:nth-child(6), #jobsTable:not(.list) th[data-col="5"] {{ display: none; }}
  #jobsTable td:nth-child(5), #jobsTable th[data-col="4"] {{ display: none !important; }}   /* seniority cell: kept for search, not shown */
  #jobsTable thead {{ right: 9rem; }}   /* leave room for the List / Cards toggle */

  /* ── List layout (default): one ~48px row per role, columns aligned to the header row, thin dividers ── */
  #jobsTable.list {{ background: var(--white); border: 1px solid var(--line); border-radius: 10px; overflow: hidden; }}
  #jobsTable.list thead {{ position: static; width: 100%; }}
  #jobsTable.list thead tr::before {{ content: none; }}
  #jobsTable.list thead tr, #jobsTable.list #tableBody tr {{
    display: grid; grid-template-columns: minmax(0, 2.8fr) minmax(0, 1.7fr) minmax(0, 1.35fr) minmax(0, 1.3fr) 8.4rem;
    grid-template-areas: "title firm loc sec date"; column-gap: 1rem; align-items: center; padding: 0 1.1rem; }}
  #jobsTable.list thead tr {{ gap: 0 1rem; min-height: 2.4rem; background: #fcfbfd; border-bottom: 1px solid var(--line); }}
  #jobsTable.list th {{ padding: .2rem 0; border-radius: 0; background: none; font-size: .64rem; font-weight: 700; letter-spacing: .12em; text-transform: uppercase;
                        color: var(--muted); text-align: left; justify-self: start; }}
  #jobsTable.list th:hover, #jobsTable.list th.asc, #jobsTable.list th.desc {{ background: none; color: var(--purple); }}
  #jobsTable.list th:nth-child(1), #jobsTable.list td:nth-child(1) {{ grid-area: title; }}
  #jobsTable.list th:nth-child(2), #jobsTable.list td:nth-child(2) {{ grid-area: firm; }}
  #jobsTable.list th:nth-child(3), #jobsTable.list td:nth-child(3) {{ grid-area: loc; }}
  #jobsTable.list th:nth-child(4), #jobsTable.list td:nth-child(4) {{ grid-area: date; }}
  #jobsTable.list th:nth-child(6), #jobsTable.list td:nth-child(6) {{ grid-area: sec; }}
  #jobsTable.list.hide-date th[data-col="3"], #jobsTable.list.hide-date td:nth-child(4) {{ display: block; }}
  #jobsTable.list #tableBody {{ gap: 0; }}
  #jobsTable.list #tableBody tr {{ min-height: 48px; border: 0; border-bottom: 1px solid var(--line); border-radius: 0; box-shadow: none; transition: background .1s; }}
  #jobsTable.list #tableBody tr:last-child {{ border-bottom: 0; }}
  #jobsTable.list #tableBody tr:hover {{ background: var(--purple-50); box-shadow: none; }}
  #jobsTable.list #tableBody td {{ min-width: 0; margin: 0; padding: .55rem 0; font-size: .8rem; color: var(--ink-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  #jobsTable.list #tableBody td:nth-child(1) {{ font-size: .86rem; font-weight: 700; }}
  #jobsTable.list #tableBody td:nth-child(2) {{ color: var(--ink); }}
  #jobsTable.list #tableBody td:nth-child(3) {{ display: block; }}
  #jobsTable.list #tableBody td:nth-child(3) .tag:not(.loc) {{ display: none; }}
  #jobsTable.list #tableBody td:nth-child(3) .tag.loc {{ display: inline; padding: 0; background: none; color: var(--ink-2); font-size: .8rem; }}
  #jobsTable.list #tableBody td:nth-child(3) .tag.loc svg {{ display: none; }}
  #jobsTable.list #tableBody td:nth-child(4) {{ padding-top: .55rem; color: var(--muted); font-size: .76rem; overflow: visible; text-overflow: clip; }}
  #jobsTable.list th[data-col="3"] {{ white-space: nowrap; overflow: visible; }}
  #jobsTable.list .dp {{ display: none; }}
  #jobsTable.list .row-new {{ vertical-align: 1px; }}
  body.list-layout #dateToggle {{ display: none; }}   /* the list always shows the date column */

  /* ── List / Cards toggle (end of the "Showing N roles" line) ── */
  #layoutToggle {{ margin-left: auto; }}
  #layoutToggle .pill {{ padding: .3rem .7rem; font-size: .74rem; }}
  body.dir-view #layoutToggle {{ display: none; }}
  .row-new {{ display: inline-block; vertical-align: 2px; margin-right: .45rem; padding: .08rem .38rem; border-radius: 999px; background: var(--purple-100);
              color: var(--purple); font-family: var(--font-body); font-size: .6rem; font-weight: 700; letter-spacing: .02em; line-height: 1.4; }}
  .tag {{ display: inline-flex; align-items: center; gap: .25rem; font-size: .7rem; font-weight: 500; color: var(--tag-fg); background: var(--tag-bg);
          border-radius: 5px; padding: .28rem .55rem; white-space: nowrap; }}
  .tag.loc svg {{ color: #a99bbb; }}
  .tag.fn {{ background: #eef4fb; color: #4a6584; }}
  .tag.pick {{ background: var(--purple-50); color: var(--purple); font-weight: 600; }}
  tr.age-fresh td:nth-child(4) {{ color: var(--new); font-weight: 700; }}

  #noResults {{ display: none; text-align: center; padding: 2.5rem 1rem; color: var(--muted); background: var(--white); border: 1px dashed var(--line); border-radius: 10px; }}

  /* ── Pagination ── */
  #pager {{ display: flex; gap: .35rem; flex-wrap: wrap; justify-content: center; align-items: center; padding: 1.4rem 0 .4rem; }}
  #pager:empty {{ display: none; }}
  #pager button {{ min-width: 2.2rem; padding: .45rem .7rem; border: 1px solid var(--line); background: var(--white); color: var(--ink-2); font-size: .78rem;
                   font-weight: 500; cursor: pointer; border-radius: 7px; }}
  #pager button:hover:not(:disabled) {{ border-color: #cdbfe3; color: var(--purple); }}
  #pager button.active {{ background: var(--purple); color: #fff; border-color: var(--purple); font-weight: 700; }}
  #pager button:disabled {{ opacity: .45; cursor: default; }}
  #pager .gap {{ color: var(--muted); padding: 0 .2rem; }}

  /* ── Organization directory ── */
  #directory {{ background: var(--white); border: 1px solid var(--line); border-radius: 10px; padding: .3rem 1.4rem 1.4rem; }}
  .dir-sector {{ padding-top: 1.3rem; }}
  .dir-sector h3 {{ font-size: .66rem; text-transform: uppercase; letter-spacing: .16em; color: var(--muted); font-weight: 700;
                    padding-bottom: .55rem; margin-bottom: .4rem; border-bottom: 1px solid var(--line); }}
  .dir-sector h3 .n {{ margin-left: .35rem; color: var(--purple); }}
  .dir-list {{ list-style: none; columns: 3 220px; column-gap: 1.6rem; }}
  .dir-list li {{ break-inside: avoid; }}
  .dir-org {{ display: flex; width: 100%; justify-content: space-between; gap: .6rem; align-items: baseline; padding: .42rem .5rem; border: 0; background: none;
              text-align: left; cursor: pointer; font-size: .86rem; font-weight: 500; color: var(--ink); border-radius: 6px; }}
  .dir-org:hover {{ background: var(--purple-50); color: var(--purple); }}
  .dir-org .dir-n {{ font-size: .7rem; color: var(--muted); white-space: nowrap; font-weight: 400; }}
  .dir-empty {{ text-align: center; padding: 2rem; color: var(--muted); }}

  /* ── Featured Positions: highlighted first tab, tile strip under the tabs, and its own view ── */
  .feat-star {{ color: #f5c76b; }}
  body.dir-view #featStrip, body.feat-view #featStrip, body.feat-view .panel, body.feat-view #dateToggle,
  body.feat-view #resultLine, body.feat-view #jobsTable thead {{ display: none !important; }}
  body.feat-view .table-wrap {{ margin-top: 1rem; }}
  #featStrip {{ margin-bottom: 1.2rem; }}
  .feat-head {{ display: flex; align-items: baseline; justify-content: space-between; gap: 1rem; margin-bottom: .7rem; }}
  .feat-head h3 {{ font-family: var(--font-display); font-size: 1rem; font-weight: 700; letter-spacing: -.01em; }}
  .feat-head .sub {{ font-family: var(--font-body); font-size: .74rem; color: var(--muted); font-weight: 400; margin-left: .55rem; letter-spacing: 0; }}
  .feat-all {{ background: none; border: 0; color: var(--purple); font-weight: 600; font-size: .78rem; cursor: pointer; white-space: nowrap; }}
  .feat-all:hover {{ text-decoration: underline; }}
  .feat-row {{ display: flex; gap: .8rem; overflow-x: auto; scroll-snap-type: x proximity; padding: .1rem .1rem .6rem; scrollbar-width: thin; }}
  .feat-tile {{ flex: 0 0 250px; scroll-snap-align: start; display: flex; flex-direction: column; gap: .3rem; padding: 1rem 1.05rem; border-radius: 10px;
                background: linear-gradient(160deg, var(--purple-50), var(--white) 65%); border: 1px solid var(--purple-200); color: var(--ink);
                transition: border-color .12s, box-shadow .12s, transform .12s; }}
  .feat-tile:hover {{ text-decoration: none; border-color: var(--purple); box-shadow: 0 8px 22px rgba(117,69,191,.14); transform: translateY(-1px); }}
  /* Firm logo: website icon in a white rounded box; the firm's initial shows if there is no image */
  .logo {{ width: 40px; height: 40px; flex-shrink: 0; display: inline-flex; align-items: center; justify-content: center; overflow: hidden;
           border-radius: 9px; background: var(--white); border: 1px solid var(--line); box-shadow: 0 1px 2px rgba(37,34,54,.05); }}
  .logo img {{ width: 72%; height: 72%; object-fit: contain; }}
  .logo:not(:has(img))::before {{ content: attr(data-initial); color: var(--purple); font-family: var(--font-display); font-weight: 700; font-size: 1rem; }}
  .logo:not(:has(img)) {{ background: var(--purple-50); border-color: #ece3f6; }}
  .feat-tile .logo {{ margin-bottom: .45rem; }}
  #tableBody td.logo-cell {{ display: none; }}
  /* Featured Positions tab: always cards, each with the firm's logo on the left */
  #tableBody td.inq-cell {{ display: none; }}
  body.feat-view #tableBody tr {{ grid-template-columns: 52px minmax(0, 1fr) auto; grid-template-areas: "logo title inq" "logo firm inq" "logo tags inq"; }}
  body.feat-view #tableBody td:nth-child(4) {{ display: none; }}
  body.feat-view #tableBody td.inq-cell {{ display: flex; grid-area: inq; align-self: center; padding-left: 1rem; }}
  body.feat-view #tableBody td.inq-cell .feat-inquire {{ margin-top: 0; padding: .5rem 1.15rem; font-size: .8rem; }}
  body.feat-view #tableBody td.logo-cell {{ display: block; grid-area: logo; }}
  body.feat-view #tableBody td.logo-cell .logo {{ width: 44px; height: 44px; }}
  body.feat-view #tableBody .tag.pick {{ display: none; }}   /* every card here is featured */
  .feat-tile .t {{ font-family: var(--font-display); font-weight: 700; font-size: .9rem; line-height: 1.35; letter-spacing: -.01em;
                   display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
  .feat-tile:hover .t {{ color: var(--purple); }}
  .feat-tile .f {{ font-size: .78rem; color: var(--purple); font-weight: 600; }}
  .feat-tile .l {{ display: inline-flex; gap: .25rem; align-items: center; font-size: .74rem; color: var(--muted); }}
  .feat-tile .tags {{ display: flex; gap: .3rem; flex-wrap: wrap; margin-top: auto; padding-top: .45rem; }}
  .feat-tile {{ position: relative; }}
  .feat-tile a.t {{ color: var(--ink); }}
  .feat-tile a.t:hover {{ text-decoration: none; }}
  .feat-tile a.t::after {{ content: ""; position: absolute; inset: 0; border-radius: 10px; }}   /* whole tile opens the job */
  .feat-inquire {{ position: relative; z-index: 1; align-self: flex-start; margin-top: .6rem; padding: .38rem .9rem; border-radius: 999px; cursor: pointer;
                   border: 1px solid #d6c4f0; background: var(--white); color: var(--purple); font-size: .74rem; font-weight: 700; }}
  .feat-inquire:hover {{ background: var(--purple); border-color: var(--purple); color: #fff; }}

  /* ── Inquiry window (preview: nothing is sent yet) ── */
  #inquiry {{ margin: auto; border: 0; padding: 0; border-radius: 14px; width: min(440px, calc(100vw - 2rem)); box-shadow: 0 30px 80px rgba(28,20,43,.35); color: var(--ink); }}
  #inquiry::backdrop {{ background: rgba(28,20,43,.45); }}
  #inquiry form {{ padding: 1.4rem 1.5rem 1.3rem; display: flex; flex-direction: column; gap: .8rem; }}
  #inquiry .iq-head {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 1rem; }}
  #inquiry h2 {{ font-family: var(--font-display); font-size: 1.1rem; font-weight: 700; letter-spacing: -.02em; }}
  #inquiry .iq-role {{ font-size: .8rem; color: var(--purple); font-weight: 600; margin-top: .2rem; }}
  #inquiry .iq-x {{ border: 0; background: none; font-size: 1.2rem; line-height: 1; color: var(--muted); cursor: pointer; padding: .1rem .3rem; border-radius: 6px; }}
  #inquiry .iq-x:hover {{ background: var(--tag-bg); color: var(--ink); }}
  #inquiry label {{ display: flex; flex-direction: column; gap: .3rem; font-size: .76rem; font-weight: 600; color: var(--ink-2); }}
  #inquiry label .lt span {{ font-weight: 400; color: var(--muted); }}
  #inquiry input, #inquiry textarea {{ font: inherit; font-size: .86rem; font-weight: 400; color: var(--ink); padding: .6rem .75rem; border: 1px solid var(--line);
                                        border-radius: 8px; background: var(--white); outline: none; }}
  #inquiry textarea {{ min-height: 5.5rem; resize: vertical; }}
  #inquiry input:focus, #inquiry textarea:focus {{ border-color: var(--purple); box-shadow: 0 0 0 3px var(--purple-100); }}
  #inquiry .iq-actions {{ display: flex; justify-content: flex-end; gap: .5rem; margin-top: .3rem; }}
  #inquiry .iq-actions button {{ padding: .6rem 1.1rem; border-radius: 8px; font-size: .82rem; font-weight: 600; cursor: pointer; }}
  #inquiry .iq-cancel {{ border: 1px solid var(--line); background: var(--white); color: var(--ink-2); }}
  #inquiry .iq-send {{ border: 0; background: var(--purple); color: #fff; }}
  #inquiry .iq-send:hover {{ background: var(--purple-dk); }}
  #inquiry .iq-done {{ padding: 1.6rem 1.5rem; text-align: center; display: flex; flex-direction: column; gap: .6rem; align-items: center; }}
  #inquiry .iq-done p {{ font-size: .86rem; color: var(--ink-2); line-height: 1.5; }}
  #inquiry .iq-done[hidden], #inquiry form[hidden] {{ display: none; }}
  .feat-more {{ align-items: center; justify-content: center; text-align: center; cursor: pointer; font-family: var(--font-display); font-weight: 700;
                font-size: .9rem; color: var(--purple); background: var(--white); border-style: dashed; }}
  #featuredIntro {{ background: linear-gradient(140deg, var(--purple-50), var(--white) 70%); border: 1px solid var(--purple-200); border-radius: 10px;
                    padding: 1.4rem 1.5rem; }}
  #featuredIntro[hidden] {{ display: none; }}
  #featuredIntro h2 {{ font-family: var(--font-display); font-size: 1.2rem; font-weight: 700; letter-spacing: -.02em; margin: .45rem 0 .4rem; }}
  #featuredIntro p {{ color: var(--ink-2); font-size: .9rem; line-height: 1.6; max-width: 680px; }}
  #featuredIntro .eyebrow {{ color: var(--purple); }}
  #featuredIntro .empty {{ margin-top: .7rem; color: var(--muted); font-size: .84rem; }}

  /* ── Top hiring organizations (sidebar) ── */
  .companies-wrap {{ display: flex; flex-direction: column; }}
  .company-chip {{ display: flex; align-items: center; justify-content: space-between; gap: .6rem; padding: .5rem .4rem; border: 0; border-top: 1px solid var(--line);
                   background: none; text-align: left; cursor: pointer; font-size: .8rem; color: var(--ink); width: 100%; }}
  .company-chip:first-child {{ border-top: 0; }}
  .company-chip:hover {{ color: var(--purple); background: var(--purple-50); }}
  .chip-name {{ font-weight: 500; }}
  .chip-count {{ background: var(--tag-bg); color: var(--tag-fg); border-radius: 5px; padding: .1rem .45rem; font-size: .7rem; font-weight: 600; }}

  footer {{ display: flex; justify-content: space-between; gap: 1rem; flex-wrap: wrap; color: var(--muted); font-size: .72rem; margin-top: 3rem;
            padding-top: 1.3rem; border-top: 1px solid var(--line); }}
  footer .legend {{ display: inline-flex; align-items: center; gap: .35rem; }}

  @media (max-width: 1400px) {{
    .layout {{ grid-template-columns: minmax(0, 1fr); }}
    .side {{ display: contents; }}
    .layout > .board {{ order: 0; }}
    .side #featStrip {{ order: -1; margin-bottom: .4rem; }}
    .side .feat-head {{ flex-direction: row; align-items: baseline; }}
    .side .feat-head .sub {{ display: inline; margin: 0 0 0 .55rem; }}
    .side .feat-row {{ flex-direction: row; overflow-x: auto; padding: .1rem .1rem .6rem; }}
    .side .feat-tile {{ flex: 0 0 250px; width: auto; }}
  }}
  @media (max-width: 1080px) {{
    .hero {{ grid-template-columns: minmax(0, 1fr) auto; grid-template-areas: "main main" "stats stats" "updated powered"; row-gap: 1.3rem; }}
    .hero-stats {{ flex-direction: row; flex-wrap: wrap; gap: 1.6rem; border-left: 0; padding-left: 0; min-width: 0; margin-left: 0; }}
    .hero-stats div {{ flex-direction: column-reverse; align-items: flex-start; gap: .25rem; }}
  }}
  @media (max-width: 640px) {{
    header {{ padding: 0 1rem; }}
    .header-inner .crumb {{ display: none; }}
    .header-inner .dash-link {{ margin-left: auto; }}
    .page {{ padding: 1rem 1rem 2rem; }}
    .hero {{ padding: 1.5rem 1.3rem; }}
    .hero-stats {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1rem; }}
    .hero-stats dd {{ font-size: 1.25rem; min-width: 0; }}
    .hero-stats dt {{ font-size: .68rem; line-height: 1.35; }}
    .hero-updated {{ white-space: nowrap; font-size: .68rem; }}
    .hero-powered {{ gap: .45rem; }}
    .hero-powered span {{ font-size: .54rem; letter-spacing: .12em; }}
    .hero-powered img {{ height: 18px; }}
    .pill-row {{ padding-left: 1rem; padding-right: 1rem; }}
    .ask {{ padding: 0 1rem 1rem; }}
    .ask-box {{ flex-wrap: wrap; padding: .4rem .4rem .4rem .85rem; }}
    #searchBox {{ font-size: 16px; }}
    .feat-tile, .side .feat-tile {{ flex-basis: 78%; }}
    .feat-head .sub, .side .feat-head .sub {{ display: block; margin: .2rem 0 0; }}
    .view-tabs {{ gap: 1rem; flex-wrap: wrap; }}
    .ask-go {{ width: 100%; }}
    #dateToggle {{ margin-left: 0; }}
    #jobsTable thead {{ position: static; margin-bottom: .6rem; }}
    #tableBody tr {{ grid-template-columns: minmax(0, 1fr); grid-template-areas: "title" "firm" "tags" "date"; padding: 1rem; }}
    #tableBody td:nth-child(4) {{ padding-top: .6rem; }}
    body.feat-view #tableBody tr {{ grid-template-columns: 44px minmax(0, 1fr); grid-template-areas: "logo title" "logo firm" "tags tags" "inq inq"; column-gap: .8rem; }}
    body.feat-view #tableBody td.inq-cell {{ padding: .8rem 0 0; }}
    #jobsTable.list thead {{ display: none; }}
    #jobsTable.list #tableBody tr {{ grid-template-columns: minmax(0, 1fr) auto; grid-template-areas: "title title" "firm date"; row-gap: 0; padding: .55rem .9rem; }}
    #jobsTable.list #tableBody td {{ padding: .1rem 0; }}
    #jobsTable.list #tableBody td:nth-child(1) {{ white-space: normal; }}
    #jobsTable.list #tableBody td:nth-child(3), #jobsTable.list #tableBody td:nth-child(5), #jobsTable.list #tableBody td:nth-child(6) {{ display: none; }}
    #jobsTable.list #tableBody td:nth-child(4) {{ padding-top: .1rem; }}
    #jobsTable thead {{ right: auto; }}
  }}
</style>
</head>
<body>

<!-- ── Welcome gate: one click, no details collected ── -->
<div id="gate" style="position:fixed;inset:0;background:radial-gradient(ellipse at 80% 100%, #5c327c 0, rgba(0,0,0,0) 60%), linear-gradient(110deg, #1c142b, #312040);display:flex;align-items:center;justify-content:center;z-index:999;padding:1rem;">
  <div style="background:#fff;padding:2.4rem 2rem 2rem;width:380px;max-width:100%;text-align:center;border-radius:14px;box-shadow:0 30px 80px rgba(0,0,0,.35);">
    <img src="https://framcompany.com/assets/fram-logo-BYQ0yDsY.png" alt="FRAM Partners" style="height:30px;margin:0 auto 1.4rem;display:block;" />
    <div class="eyebrow" style="color:var(--muted);">iConnections &times; Fram</div>
    <h2 style="font-family:var(--font-display);font-size:1.45rem;font-weight:700;letter-spacing:-.03em;color:var(--ink);margin:.5rem 0 1.6rem;">Alternative Investment Job Board</h2>
    <button id="gate-btn" style="width:100%;padding:.8rem;background:var(--purple);color:#fff;border:none;border-radius:8px;font-size:.88rem;font-weight:600;cursor:pointer;">View jobs &rarr;</button>
  </div>
</div>

<script>
// One click to enter; remembered on this browser so returning visitors skip it.
function openBoard() {{
  document.getElementById("gate").style.display = "none";
  try {{ localStorage.setItem("fram_gate_passed", "1"); }} catch (e) {{}}
}}
try {{ if (localStorage.getItem("fram_gate_passed") === "1") openBoard(); }} catch (e) {{}}
document.getElementById("gate-btn").addEventListener("click", openBoard);
</script>

<header>
  <div class="header-inner">
    <img class="logo-ic" src="assets/iconnections_logo_white.png" alt="iConnections" />
    <span class="divider"></span>
    <img class="logo-fram" src="https://raw.githubusercontent.com/fram-marketplace/allocator-jobs/main/Fram_F_Logo_WhitePNG%20(1).png" alt="FRAM Partners" />
    <span class="crumb">Alternative Investment Talent</span>
    <a class="dash-link" href="overview.html">Dashboard</a>
  </div>
</header>

<main class="page">

  <section class="hero">
    <div class="hero-main">
      <div class="eyebrow">iConnections &times; Fram &middot; Alternative Investment Talent</div>
      <h1>Alternative Investment Jobs</h1>
      <p>Investment roles across private markets, hedge funds, endowments, pensions, family offices and sovereign wealth funds in the US &amp; Canada.</p>
    </div>
    <dl class="hero-stats">
      <div><dt>open roles</dt><dd>{stats["total"]}</dd></div>
      <div><dt>organizations</dt><dd>{stats["orgs"]}</dd></div>
      <div><dt>posted in the past 7 days</dt><dd id="heroNew">&ndash;</dd></div>
    </dl>
    <div class="hero-updated">Updated {updated_day}</div>
    <div class="hero-powered">
      <span>Powered by</span>
      <img src="https://raw.githubusercontent.com/fram-marketplace/allocator-jobs/main/Fram_F_Logo_WhitePNG%20(1).png" alt="FRAM Partners" />
    </div>
  </section>

  <div class="layout">

    <!-- Jobs list / Organization directory (same filters drive both views) -->
    <section class="board table-section">
      <div class="view-tabs" role="tablist">
        <button type="button" class="view-tab" id="tabFeat" data-view="featured" role="tab" aria-selected="false">Featured Positions</button>
        <button type="button" class="view-tab active" id="tabJobs" data-view="jobs" role="tab" aria-selected="true">Jobs <span class="badge" id="tabJobsN"></span></button>
        <button type="button" class="view-tab" id="tabDir" data-view="dir" role="tab" aria-selected="false">Organization Directory <span class="badge" id="tabDirN"></span></button>
      </div>
      <section id="featuredIntro" hidden>
        <div class="eyebrow">Featured Positions</div>
        <h2>Hand-picked standout roles</h2>
        <p>A short list of standout roles, hand-picked by the iConnections and Fram teams, from among the most compelling openings in alternative investments.</p>
        {'' if featured_n else '<p class="empty">No featured positions are listed right now. Check back soon.</p>'}
      </section>
      <div class="panel">
        <div class="table-toolbar">
          <div style="display:flex;align-items:center;gap:.9rem;flex-wrap:wrap;">
            <h2 id="viewTitle">All Roles</h2>
            <div class="ms" id="newJobs">
              <button type="button" class="ms-btn" id="newJobsBtn"><span class="new-star">&#9733;</span> New jobs &#9662;</button>
              <div class="ms-panel" style="min-width:190px;">
                <label class="ms-opt"><input type="radio" name="newJobsRange" value="7"> Past 7 days <span id="newCount7"></span></label>
                <label class="ms-opt"><input type="radio" name="newJobsRange" value="30"> Past 30 days <span id="newCount30"></span></label>
                <div class="ms-foot"><a id="newJobsClear">Clear</a></div>
              </div>
            </div>
          </div>
        </div>
        <div class="ask">
          <form class="ask-box" id="askForm" role="search">
            <span class="ask-icon" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/></svg></span>
            <input id="searchBox" type="search" autocomplete="off" enterkeyhint="search" placeholder="Describe the role you're looking for…" aria-label="Describe the role you're looking for" />
            <button type="submit" class="ask-go">Search <span aria-hidden="true">&rarr;</span></button>
          </form>
          <div class="ask-suggest" id="askSuggest">
            <span class="lbl">Try</span>
            <button type="button" data-q="Senior private equity roles in New York">Senior private equity roles in New York</button>
            <button type="button" data-q="Analyst roles at pensions">Analyst roles at pensions</button>
            <button type="button" data-q="Private credit VP or director roles">Private credit VP or director roles</button>
            <button type="button" data-q="Investor relations roles">Investor relations roles</button>
            <button type="button" data-q="New jobs in Toronto this month">New jobs in Toronto this month</button>
          </div>
          <div class="ask-reply" id="askReply" hidden aria-live="polite"></div>
        </div>
        <div class="filter-bar" id="filterBar"></div>
      </div>
      <div class="result-line" id="resultLine"></div>
      <div id="directory" hidden></div>
      <div class="table-wrap">
        <table id="jobsTable" class="hide-date list">
          <thead>
            <tr>
              <th data-col="0">Title <span class="sort-icon"></span></th>
              <th data-col="1">Company <span class="sort-icon"></span></th>
              <th data-col="2">Location <span class="sort-icon"></span></th>
              <th data-col="3">Date posted <span class="sort-icon"></span></th>
              <th data-col="4">Seniority <span class="sort-icon"></span></th>
              <th data-col="5">Sector <span class="sort-icon"></span></th>
            </tr>
          </thead>
          <tbody id="tableBody">
            {rows if rows else '<tr><td colspan="6" style="text-align:center;padding:2rem;color:#94a3b8;">No allocator roles found in dataset.</td></tr>'}
          </tbody>
        </table>
        <div id="noResults">No roles match these filters.</div>
      </div>
      <nav id="pager" aria-label="Job pages"></nav>
    </section>

    <aside class="side">
      {fram_html}
    </aside>

  </div>

  <!-- Inquiry window: preview only, nothing is sent or stored yet -->
  <dialog id="inquiry" aria-labelledby="iqTitle">
    <form id="iqForm" method="dialog" novalidate>
      <div class="iq-head">
        <div><h2 id="iqTitle">Inquire about this role</h2><div class="iq-role" id="iqRole"></div></div>
        <button type="button" class="iq-x" id="iqClose" aria-label="Close">&times;</button>
      </div>
      <label>Name<input name="name" autocomplete="name" required></label>
      <label>Email<input name="email" type="email" autocomplete="email" required></label>
      <label><span class="lt">LinkedIn <span>(optional)</span></span><input name="linkedin" type="url" placeholder="https://www.linkedin.com/in/…"></label>
      <label><span class="lt">Relevant experience <span>(optional)</span></span><textarea name="experience" placeholder="A few lines on why this role fits"></textarea></label>
      <div class="iq-actions"><button type="button" class="iq-cancel" id="iqCancel">Cancel</button><button type="submit" class="iq-send">Submit inquiry</button></div>
    </form>
    <div class="iq-done" id="iqDone" hidden>
      <h2>Thanks for your interest</h2>
      <p>Inquiries aren't being sent yet: this form is a preview of how expressing interest in a featured role will work.</p>
      <div class="iq-actions"><button type="button" class="iq-send" id="iqOk">Close</button></div>
    </div>
  </dialog>

  <footer>
    <span>iConnections &times; Fram &middot; Alternative investment job board &middot; Updated {updated}</span>
    <span class="legend"><span class="row-new">New</span> Posted in the past 7 days</span>
  </footer>

</main>

<script>
const FIRM_ALIASES = {firm_aliases_json};   // from data/orgs.csv: firm -> other names it goes by
// ── Search, pills, multi-select filters, chips ──
const searchBox = document.getElementById("searchBox");
const tableBody = document.getElementById("tableBody");
const noResults = document.getElementById("noResults");
const filterBar = document.getElementById("filterBar");
const resultLine = document.getElementById("resultLine");

const SENIORITY_ORDER = ["Intern / Entry","Analyst / Associate","Senior Associate / Manager","Director / VP / Principal","Executive / Head","Not specified"];
const CORE_SECTORS = ["Private Equity", "Growth Equity", "Venture Capital", "Private Credit", "Multi-strategy Alternatives"];
const SIDES = [["", "All"], ["LP", "Allocator / LP"], ["GP", "Direct / GP"]];

// Dropdown filters: label, how to read a value list from a row, optional fixed option order
const SECTOR_RANK = s => {{ const i = CORE_SECTORS.indexOf(s); return i >= 0 ? i : (s === "Not classified" || !s) ? 99 : 50; }};
const FILTERS = [
  {{ key: "sector",    label: "Sector",    get: r => [r.dataset.sector || "Not classified"], rank: SECTOR_RANK }},
  {{ key: "function",  label: "Function",  get: r => [r.dataset.function || "Investment"], order: {functions_json} }},
  {{ key: "company",   label: "Company",   get: r => [r.dataset.company || ""] }},
  {{ key: "metro",     label: "Location",  get: r => [r.dataset.metro || "Remote / Unknown"], byCount: true, last: ["Other US", "Other Canada", "Remote / Unknown"] }},
  {{ key: "seniority", label: "Seniority", get: r => [r.dataset.seniority || "Not specified"], order: SENIORITY_ORDER }},
];
const selected = {{}};   // key -> Set of chosen values (empty = no restriction)
const FUNCTIONS = {functions_json};
const sideSel = new Set();     // empty = All; "LP" and/or "GP" (multi-select)
let framOnly = false;          // true = only Featured Positions (set by the Ask box; the Featured tab is its own view)
let newRange = 0;      // 0 = all jobs, 7, or 30
// Ask box state: keyword groups (each group = alternatives; every group must match, or any group when textAny)
let textTerms = [], textAny = false, textLabel = "";


// ── "New jobs" windows are measured from the visitor's date at page load, so they stay current between daily rebuilds.
//    Jobs with no readable posted date never match 7 / 30 days (they only show with no range chosen). ──
function daysAgo(row) {{
  const d = (row.dataset.date || "").trim();
  const m = d.split("-").map(Number);
  if (m.length !== 3 || m.some(isNaN) || d.length !== 10) return null;
  const now = new Date(), today = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  return Math.round((today - Date.UTC(m[0], m[1] - 1, m[2])) / 86400000);
}}
function inRange(row, n) {{ const a = daysAgo(row); return a !== null && a >= -1 && a <= n; }}

function hayOf(r) {{ return r._hay || (r._hay = (r.textContent + " " + (r.dataset.sector || "") + " " + (r.dataset.seniority || "") + " " + (r.dataset.metro || "")).toLowerCase()); }}
function termsMatch(r) {{
  if (!textTerms.length) return true;
  const h = hayOf(r), hit = g => g.some(t => t(h));
  return textAny ? textTerms.some(hit) : textTerms.every(hit);
}}

function passes(row, ignore) {{
  if (!termsMatch(row)) return false;
  for (const f of FILTERS) {{
    const sel = selected[f.key];
    if (sel && sel.size && !f.get(row).some(v => sel.has(v))) return false;
  }}
  if (ignore !== "side" && sideSel.size && !sideSel.has(row.dataset.side)) return false;
  if (framOnly && row.dataset.fram !== "1") return false;
  if (newRange && !inRange(row, newRange)) return false;
  return true;
}}

// Focus (Allocator / LP vs Direct / GP): a small toggle at the end of the dropdown row
function buildPills() {{
  const dp = document.createElement("span"); dp.id = "sidePills";
  dp.innerHTML = '<span class="pill-label">Focus</span><span class="seg"></span>';
  SIDES.forEach(([v, label]) => {{
    const b = document.createElement("button"); b.type = "button"; b.className = "pill"; b.dataset.v = v;
    b.textContent = label;
    b.addEventListener("click", () => {{
      if (v === "") sideSel.clear(); else if (sideSel.has(v)) sideSel.delete(v); else sideSel.add(v);
      filterTable();
    }});
    dp.querySelector(".seg").appendChild(b);
  }});
  filterBar.appendChild(dp);
}}

function updatePills() {{
  document.querySelectorAll("#sidePills .pill[data-v]").forEach(b => {{
    b.classList.toggle("active", b.dataset.v === "" ? sideSel.size === 0 : sideSel.has(b.dataset.v));
  }});
}}

function buildFilters() {{
  const rows = Array.from(tableBody.rows);
  FILTERS.forEach(f => {{
    selected[f.key] = new Set();
    f._labs = {{}};
    const counts = {{}};
    rows.forEach(r => {{ f.get(r).forEach(v => {{ if (v) counts[v] = (counts[v] || 0) + 1; }}); }});
    let opts = Object.keys(counts);
    const lastIdx = o => (f.last || []).indexOf(o);
    opts = f.rank ? opts.sort((a, b) => f.rank(a) - f.rank(b) || a.localeCompare(b))
         : f.order ? opts.filter(o => f.order.includes(o)).sort((a, b) => f.order.indexOf(a) - f.order.indexOf(b))
         : f.byCount ? opts.sort((a, b) => (lastIdx(a) >= 0) - (lastIdx(b) >= 0) || lastIdx(a) - lastIdx(b) || counts[b] - counts[a] || a.localeCompare(b))
                     : opts.sort((a, b) => a.localeCompare(b));
    if (!opts.length) return;
    const wrap = document.createElement("div"); wrap.className = "ms";
    const btn = document.createElement("button"); btn.type = "button"; btn.className = "ms-btn";
    const panel = document.createElement("div"); panel.className = "ms-panel";
    let search = null;
    if (opts.length > 8) {{
      search = document.createElement("input"); search.className = "ms-search"; search.placeholder = "Search " + f.label.toLowerCase() + "…";
      panel.appendChild(search);
    }}
    const list = document.createElement("div"); list.className = "ms-list";
    opts.forEach(o => {{
      const lab = document.createElement("label"); lab.className = "ms-opt"; lab.dataset.v = o.toLowerCase();
      const cb = document.createElement("input"); cb.type = "checkbox";
      cb.addEventListener("change", () => {{ cb.checked ? selected[f.key].add(o) : selected[f.key].delete(o); filterTable(); }});
      lab.appendChild(cb); lab.appendChild(document.createTextNode(o));
      lab._cb = cb; f._labs[o] = lab; list.appendChild(lab);
    }});
    panel.appendChild(list);
    const foot = document.createElement("div"); foot.className = "ms-foot";
    const clr = document.createElement("a"); clr.textContent = "Clear";
    clr.addEventListener("click", () => {{ f._reset(); filterTable(); }});
    foot.appendChild(clr); panel.appendChild(foot);
    f._update = () => {{
      const n = selected[f.key].size;
      btn.textContent = f.label + (n ? " (" + n + ")" : "") + " ▾";
      btn.classList.toggle("active", n > 0);
    }};
    f._update();
    btn.addEventListener("click", e => {{
      e.stopPropagation();
      document.querySelectorAll(".ms.open").forEach(m => {{ if (m !== wrap) m.classList.remove("open"); }});
      wrap.classList.toggle("open");
    }});
    panel.addEventListener("click", e => e.stopPropagation());
    if (search) search.addEventListener("input", () => {{
      const q = search.value.toLowerCase();
      list.querySelectorAll(".ms-opt").forEach(l => l.style.display = l.dataset.v.includes(q) ? "" : "none");
    }});
    wrap.appendChild(btn); wrap.appendChild(panel); filterBar.appendChild(wrap);
    f._reset = () => {{ selected[f.key].clear(); list.querySelectorAll("input").forEach(c => c.checked = false); }};
    f._remove = v => {{ selected[f.key].delete(v); if (f._labs[v]) f._labs[v]._cb.checked = false; }};
  }});
  document.addEventListener("click", () => document.querySelectorAll(".ms.open").forEach(m => m.classList.remove("open")));
}}

function buildNewJobs() {{
  const wrap = document.getElementById("newJobs"), btn = document.getElementById("newJobsBtn");
  const rows = Array.from(tableBody.rows);
  [7, 30].forEach(n => {{ document.getElementById("newCount" + n).textContent = "(" + rows.filter(r => inRange(r, n)).length + ")"; }});
  const hn = document.getElementById("heroNew"); if (hn) hn.textContent = rows.filter(r => inRange(r, 7)).length;
  window.setNewRange = n => {{
    newRange = n;
    wrap.querySelectorAll("input").forEach(i => i.checked = (+i.value === n));
    btn.classList.toggle("active", n > 0);
  }};
  wrap.querySelectorAll("input").forEach(i => i.addEventListener("change", () => {{ window.setNewRange(+i.value); filterTable(); }}));
  document.getElementById("newJobsClear").addEventListener("click", () => {{ window.setNewRange(0); filterTable(); }});
  btn.addEventListener("click", e => {{
    e.stopPropagation();
    document.querySelectorAll(".ms.open").forEach(m => {{ if (m !== wrap) m.classList.remove("open"); }});
    wrap.classList.toggle("open");
  }});
  wrap.querySelector(".ms-panel").addEventListener("click", e => e.stopPropagation());
}}

function clearEverything() {{
  FILTERS.forEach(f => f._reset && f._reset());
  FILTERS.forEach(f => f._update && f._update());
  window.setNewRange(0); sideSel.clear(); framOnly = false; searchBox.value = "";
  textTerms = []; textAny = false; textLabel = ""; askReply.hidden = true; askSuggest.hidden = false;
  filterTable();
}}

function renderChips(visible) {{
  const chips = [];
  sideSel.forEach(v => chips.push([v === "LP" ? "Allocator / LP" : "Direct / GP", () => sideSel.delete(v)]));
  if (framOnly) chips.push(["Featured Positions", () => {{ framOnly = false; }}]);
  if (newRange) chips.push(["New jobs: past " + newRange + " days", () => window.setNewRange(0)]);
  FILTERS.forEach(f => selected[f.key].forEach(v => chips.push([v, () => f._remove(v)])));
  if (textTerms.length) chips.push(["“" + textLabel + "”" + (textAny ? " (any word)" : ""), () => {{ textTerms = []; textAny = false; textLabel = ""; }}]);
  resultLine.innerHTML = "";
  const c = document.createElement("span"); c.className = "count";
  const first = (page - 1) * pageSize() + 1, last = Math.min(page * pageSize(), visible);
  const noun = view === "featured" ? (visible === 1 ? " featured position" : " featured positions") : (visible === 1 ? " role" : " roles");
  c.textContent = view === "dir" ? "Showing " + dirOrgs + (dirOrgs === 1 ? " organization" : " organizations") + " · " + visible + (visible === 1 ? " role" : " roles")
                : visible > pageSize() ? "Showing " + first + "–" + last + " of " + visible + noun
                                      : "Showing " + visible + noun;
  resultLine.appendChild(c);
  chips.forEach(([label, remove]) => {{
    const el = document.createElement("span"); el.className = "fchip"; el.appendChild(document.createTextNode(label));
    const x = document.createElement("button"); x.type = "button"; x.textContent = "✕"; x.setAttribute("aria-label", "Remove " + label);
    x.addEventListener("click", () => {{ remove(); filterTable(); }});
    el.appendChild(x); resultLine.appendChild(el);
  }});
  if (chips.length > 1) {{
    const all = document.createElement("button"); all.type = "button"; all.id = "clearAll"; all.textContent = "Clear all";
    all.addEventListener("click", clearEverything); resultLine.appendChild(all);
  }}
  resultLine.appendChild(layoutToggle);   // List / Cards, at the right end of the line
}}

// ── Pagination: at most pageSize() roles on screen; any filter change goes back to page 1 ──
// List (default) shows 50 per page, Cards 25; the choice is remembered in this browser
let layout = "list";
try {{ if (localStorage.getItem("fram_layout") === "cards") layout = "cards"; }} catch (e) {{}}
const effectiveLayout = () => view === "featured" ? "cards" : layout;   // Featured Positions always shows cards
const pageSize = () => effectiveLayout() === "list" ? 50 : 25;
let page = 1;
const pager = document.getElementById("pager");

function renderPage(scroll) {{
  const rows = Array.from(tableBody.rows).filter(r => r.dataset.company !== undefined);
  // Featured Positions view: every featured role, whatever the Jobs filters are
  const matched = view === "featured" ? rows.filter(r => r.dataset.fram === "1") : rows.filter(r => r._match);
  const pages = Math.max(1, Math.ceil(matched.length / pageSize()));
  page = Math.min(Math.max(1, page), pages);
  const start = (page - 1) * pageSize(), end = start + pageSize();
  rows.forEach(r => {{ r.style.display = "none"; }});
  matched.slice(start, end).forEach(r => {{ r.style.display = ""; }});
  renderChips(matched.length);
  renderPager(pages);
  if (scroll) document.querySelector(view === "featured" ? ".view-tabs" : ".table-toolbar").scrollIntoView({{ behavior: "smooth", block: "start" }});
}}

function renderPager(pages) {{
  pager.innerHTML = "";
  if (pages <= 1) return;
  const add = (label, target, opts) => {{
    const b = document.createElement("button"); b.type = "button"; b.textContent = label;
    if (opts && opts.aria) b.setAttribute("aria-label", opts.aria);
    if (target === page && !(opts && opts.nav)) {{ b.classList.add("active"); b.setAttribute("aria-current", "page"); }}
    if (target < 1 || target > pages || (opts && opts.nav && target === page)) b.disabled = true;
    b.addEventListener("click", () => {{ page = target; renderPage(true); }});
    pager.appendChild(b);
  }};
  const gap = () => {{ const s = document.createElement("span"); s.className = "gap"; s.textContent = "…"; pager.appendChild(s); }};
  add("‹ Prev", page - 1, {{ nav: true, aria: "Previous page" }});
  // first, last, and the pages around the current one; "…" for the rest
  const show = new Set([1, pages, page - 1, page, page + 1]);
  let prev = 0;
  for (let p = 1; p <= pages; p++) {{
    if (!show.has(p)) continue;
    if (p - prev > 1) gap();
    add(String(p), p, {{ aria: "Page " + p }});
    prev = p;
  }}
  add("Next ›", page + 1, {{ nav: true, aria: "Next page" }});
}}

function filterTable() {{
  const rows = Array.from(tableBody.rows).filter(r => r.dataset.company !== undefined);
  let visible = 0;
  rows.forEach(row => {{
    row._match = passes(row, null);
    if (row._match) visible++;
  }});
  FILTERS.forEach(f => f._update && f._update());
  updatePills();
  document.getElementById("tabJobsN").textContent = visible;
  document.getElementById("tabDirN").textContent = new Set(rows.filter(r => r._match).map(r => r.dataset.company)).size;
  page = 1;
  if (view === "dir") renderDirectory(rows);
  renderPage(false);
  noResults.style.display = visible === 0 && view === "jobs" ? "block" : "none";
}}

// ── Organization directory: organizations with at least one role passing the current filters,
//    grouped by sector (core sectors first, then the rest A–Z, "Not classified" last), names A–Z.
//    Clicking a name sets the Company filter to that organization and switches to the Jobs view. ──
let view = "jobs";
let dirOrgs = 0;
const directory = document.getElementById("directory");

function renderDirectory(rows) {{
  const groups = {{}};   // sector -> company -> role count
  const orgs = new Set();
  rows.forEach(r => {{
    if (!r._match) return;
    const s = r.dataset.sector || "Not classified", c = r.dataset.company;
    if (!c) return;
    (groups[s] = groups[s] || {{}})[c] = (groups[s][c] || 0) + 1;
    orgs.add(c);
  }});
  dirOrgs = orgs.size;
  directory.innerHTML = "";
  const sectors = Object.keys(groups).sort((a, b) => SECTOR_RANK(a) - SECTOR_RANK(b) || a.localeCompare(b));
  if (!sectors.length) {{
    const e = document.createElement("div"); e.className = "dir-empty"; e.textContent = "No organizations match these filters.";
    directory.appendChild(e); return;
  }}
  sectors.forEach(s => {{
    const names = Object.keys(groups[s]).sort((a, b) => a.localeCompare(b, undefined, {{ sensitivity: "base" }}));
    const sec = document.createElement("section"); sec.className = "dir-sector";
    const h = document.createElement("h3"); h.textContent = s;
    const n = document.createElement("span"); n.className = "n"; n.textContent = "· " + names.length;
    h.appendChild(n); sec.appendChild(h);
    const ul = document.createElement("ul"); ul.className = "dir-list";
    names.forEach(name => {{
      const li = document.createElement("li");
      const b = document.createElement("button"); b.type = "button"; b.className = "dir-org";
      b.title = "Show roles at " + name;
      const nm = document.createElement("span"); nm.className = "dir-name"; nm.textContent = name;
      const ct = document.createElement("span"); ct.className = "dir-n"; ct.textContent = groups[s][name] + (groups[s][name] === 1 ? " role" : " roles");
      b.appendChild(nm); b.appendChild(ct);
      b.addEventListener("click", () => showOrg(name));
      li.appendChild(b); ul.appendChild(li);
    }});
    sec.appendChild(ul); directory.appendChild(sec);
  }});
}}

function showOrg(name) {{
  const f = FILTERS.find(x => x.key === "company");
  f._reset();
  selected.company.add(name);
  if (f._labs[name]) f._labs[name]._cb.checked = true;
  setView("jobs");
  document.querySelector(".table-toolbar").scrollIntoView({{ behavior: "smooth", block: "start" }});
}}

function setView(v) {{
  view = v;
  document.body.classList.toggle("dir-view", v === "dir");
  document.body.classList.toggle("feat-view", v === "featured");
  directory.hidden = v !== "dir";
  document.getElementById("featuredIntro").hidden = v !== "featured";
  applyLayout();
  document.querySelectorAll(".view-tab").forEach(t => {{
    const on = t.dataset.view === v; t.classList.toggle("active", on); t.setAttribute("aria-selected", on);
  }});
  document.getElementById("viewTitle").textContent = v === "dir" ? "Organization Directory" : "All Roles";
  try {{ history.replaceState(null, "", v === "dir" ? "#directory" : v === "featured" ? "#featured" : location.pathname + location.search); }} catch (e) {{}}
  filterTable();
}}
document.querySelectorAll(".view-tab").forEach(t => t.addEventListener("click", () => setView(t.dataset.view)));
// "View all" in the Featured Positions strip opens the Featured tab
document.querySelectorAll("[data-goto='featured']").forEach(b => b.addEventListener("click", () => {{
  setView("featured"); document.querySelector(".view-tabs").scrollIntoView({{ behavior: "smooth", block: "start" }});
}}));

// ── Ask box: plain-English search. A sentence becomes the board's own filters (shown as removable chips) plus keywords.
//    Runs entirely in the page: sectors / institution types, seniority, cities, firm names, LP / GP, recency, Featured Positions;
//    leftover words must all appear in the role (title, firm, location, tags). Nothing is sent anywhere. ──
const askReply = document.getElementById("askReply");
const askForm = document.getElementById("askForm");
const askSuggest = document.getElementById("askSuggest");

const ASK_CORE = {{ "private equity": "Private Equity", "pe": "Private Equity", "buyout": "Private Equity", "buyouts": "Private Equity",
  "growth equity": "Growth Equity", "growth": "Growth Equity", "venture capital": "Venture Capital", "venture": "Venture Capital", "vc": "Venture Capital",
  "private credit": "Private Credit", "credit": "Private Credit", "direct lending": "Private Credit", "private debt": "Private Credit", "debt": "Private Credit",
  "multi-strategy": "Multi-strategy Alternatives", "multi strategy": "Multi-strategy Alternatives", "multistrategy": "Multi-strategy Alternatives",
  "multi-strat": "Multi-strategy Alternatives", "multi strat": "Multi-strategy Alternatives", "multi-manager": "Multi-strategy Alternatives", "multi manager": "Multi-strategy Alternatives" }};
// when an institution type or a firm is named too, an asset class is read as words in the title instead (e.g. "private equity roles at pensions")
const ASK_CORE_WORDS = {{ "Private Equity": ["private equity", "buyout"], "Growth Equity": ["growth"], "Venture Capital": ["venture"],
  "Private Credit": ["credit", "lending", "debt"], "Multi-strategy Alternatives": ["multi-strat", "multi strat", "multi-strategy", "multi-manager"] }};
const ASK_TYPES = {{ "pension": "Pension / Retirement", "pensions": "Pension / Retirement", "pension fund": "Pension / Retirement", "pension funds": "Pension / Retirement",
  "pension plan": "Pension / Retirement", "pension plans": "Pension / Retirement", "retirement system": "Pension / Retirement", "retirement": "Pension / Retirement",
  "endowment": "Endowment / Foundation", "endowments": "Endowment / Foundation", "foundation": "Endowment / Foundation", "foundations": "Endowment / Foundation",
  "university": "Endowment / Foundation", "universities": "Endowment / Foundation", "family office": "Family Office", "family offices": "Family Office",
  "sovereign wealth": "Sovereign Wealth", "sovereign wealth fund": "Sovereign Wealth", "sovereign wealth funds": "Sovereign Wealth", "sovereign": "Sovereign Wealth", "swf": "Sovereign Wealth",
  "hedge fund": "Hedge Fund", "hedge funds": "Hedge Fund", "ocio": "Investment Consultant / OCIO", "investment consultant": "Investment Consultant / OCIO",
  "investment consultants": "Investment Consultant / OCIO", "consultant": "Investment Consultant / OCIO", "consultants": "Investment Consultant / OCIO",
  "wealth management": "Wealth Management", "wealth manager": "Wealth Management", "wealth managers": "Wealth Management", "private wealth": "Wealth Management", "ria": "Wealth Management",
  "real estate": "Real Estate", "reit": "Real Estate", "secondaries": "Secondaries" }};
const L_IN = "Intern / Entry", L_AN = "Analyst / Associate", L_SR = "Senior Associate / Manager", L_VP = "Director / VP / Principal", L_EX = "Executive / Head";
const ASK_LEVELS = {{ "intern": [L_IN], "interns": [L_IN], "internship": [L_IN], "internships": [L_IN], "entry level": [L_IN], "entry-level": [L_IN], "graduate": [L_IN],
  "new grad": [L_IN], "campus": [L_IN], "student": [L_IN], "students": [L_IN], "junior": [L_IN, L_AN],
  "analyst": [L_AN], "analysts": [L_AN], "associate": [L_AN], "associates": [L_AN],
  "senior analyst": [L_SR], "senior analysts": [L_SR], "senior associate": [L_SR], "senior associates": [L_SR], "avp": [L_SR], "assistant vice president": [L_SR],
  "mid-level": [L_SR], "mid level": [L_SR],
  "vp": [L_VP], "vps": [L_VP], "vice president": [L_VP], "vice presidents": [L_VP], "svp": [L_VP], "senior vice president": [L_VP],
  "director": [L_VP], "directors": [L_VP], "principal": [L_VP], "principals": [L_VP],
  "managing director": [L_EX], "managing directors": [L_EX], "md": [L_EX], "mds": [L_EX], "head": [L_EX], "head of": [L_EX], "executive": [L_EX], "executives": [L_EX],
  "c-suite": [L_EX], "leadership": [L_EX], "partner": [L_EX],
  "senior": [L_SR, L_VP, L_EX], "experienced": [L_SR, L_VP, L_EX], "seasoned": [L_SR, L_VP, L_EX] }};
const ASK_SIDE = {{ "lp": "LP", "lps": "LP", "allocator": "LP", "allocators": "LP", "limited partner": "LP", "limited partners": "LP", "asset owner": "LP", "asset owners": "LP",
  "gp": "GP", "gps": "GP", "general partner": "GP", "general partners": "GP", "direct investing": "GP", "fund manager": "GP", "fund managers": "GP" }};
const ASK_NEW = {{ "new": 7, "newest": 7, "latest": 7, "recent": 7, "recently posted": 7, "just posted": 7, "this week": 7, "past week": 7, "last week": 7,
  "last 7 days": 7, "past 7 days": 7, "today": 7, "yesterday": 7, "this month": 30, "past month": 30, "last month": 30, "last 30 days": 30, "past 30 days": 30 }};
const ASK_FRAM = ["featured positions", "featured position", "featured roles", "featured jobs", "featured", "fram picks", "fram pick", "fram selections", "fram selection",
  "fram", "curated", "hand-picked", "handpicked", "hand picked", "standout", "standout roles"];
const ASK_METRO_EXTRA = {{ "New York": ["nyc", "ny", "manhattan", "new york city", "brooklyn"],
  "San Francisco Bay Area": ["san francisco", "sf", "bay area", "silicon valley", "palo alto", "menlo park", "san jose"],
  "Los Angeles": ["la", "l.a.", "santa monica", "socal"], "Washington, DC": ["washington", "dc", "d.c.", "washington dc"],
  "Miami / South Florida": ["miami", "south florida", "florida", "palm beach"], "Fairfield County, CT": ["fairfield", "greenwich", "stamford"],
  "Hartford / New Haven, CT": ["hartford", "new haven"], "Dallas–Fort Worth": ["dallas", "fort worth", "dfw"], "Research Triangle, NC": ["raleigh", "durham", "research triangle"] }};
const ASK_REGIONS = {{ "canada": m => /Other Canada|Toronto|Vancouver|Montreal|Ottawa|Calgary|Edmonton|Winnipeg/.test(m), "canadian": m => /Other Canada|Toronto|Vancouver|Montreal|Ottawa|Calgary|Edmonton|Winnipeg/.test(m),
  "connecticut": m => /, CT$/.test(m), "ct": m => /, CT$/.test(m), "texas": m => /Dallas|Houston|Austin|San Antonio/.test(m),
  "california": m => /Los Angeles|San Francisco|San Diego/.test(m), "remote": m => m === "Remote / Unknown" }};
// words that name a phrase better matched in the role itself
const F_INV = "Investment", F_IR = "Investor Relations / Capital Formation", F_OPS = "Operations", F_FIN = "Finance", F_LEG = "Legal", F_TECH = "Technology";
const ASK_FUNCTIONS = {{ "investment team": F_INV, "investment teams": F_INV, "investing team": F_INV, "front office": F_INV, "deal team": F_INV, "deal teams": F_INV,
  "investment professional": F_INV, "investment professionals": F_INV, "investing roles": F_INV, "investing jobs": F_INV,
  "investor relations": F_IR, "ir": F_IR, "capital formation": F_IR, "fundraising": F_IR, "capital raising": F_IR, "client solutions": F_IR, "business development": F_IR,
  "marketing": F_IR, "product specialist": F_IR, "product specialists": F_IR,
  "operations": F_OPS, "ops": F_OPS, "operational": F_OPS, "middle office": F_OPS, "back office": F_OPS, "fund operations": F_OPS, "investment operations": F_OPS,
  "operational due diligence": F_OPS,
  "finance": F_FIN, "accounting": F_FIN, "accountant": F_FIN, "accountants": F_FIN, "fund accounting": F_FIN, "valuation": F_FIN, "valuations": F_FIN, "fp&a": F_FIN,
  "tax": F_FIN, "treasury": F_FIN, "controller": F_FIN, "audit": F_FIN,
  "legal": F_LEG, "lawyer": F_LEG, "lawyers": F_LEG, "attorney": F_LEG, "attorneys": F_LEG, "counsel": F_LEG, "general counsel": F_LEG, "compliance": F_LEG,
  "technology": F_TECH, "tech roles": F_TECH, "tech jobs": F_TECH, "tech team": F_TECH, "engineering": F_TECH, "engineer": F_TECH, "engineers": F_TECH, "software": F_TECH, "developer": F_TECH, "developers": F_TECH,
  "it roles": F_TECH, "it jobs": F_TECH, "it support": F_TECH, "data science": F_TECH, "data scientist": F_TECH, "cybersecurity": F_TECH, "cyber": F_TECH }};
const ASK_PHRASES = {{ "portfolio manager": ["portfolio manager"], "pm": ["portfolio manager"],
  "investment officer": ["investment officer"], "real assets": ["real assets"], "infrastructure": ["infrastructure"], "infra": ["infrastructure"],
  "fund of funds": ["fund of funds"], "co-investment": ["co-invest"], "co-invest": ["co-invest"], "coinvest": ["co-invest"], "quant": ["quant"], "quantitative": ["quant"],
  "cio": ["chief investment officer", "cio"], "chief investment officer": ["chief investment officer", "cio"], "cfo": ["chief financial officer", "cfo"],
  "coo": ["chief operating officer", "coo"], "esg": ["esg", "sustainab", "impact"], "impact": ["impact"],
  "risk": ["risk"], "data": ["data"], "research": ["research"], "new jersey": ["new jersey", " nj"],
  "technology investing": ["technology", "tech"], "tech investing": ["technology", "tech"], "technology investments": ["technology", "tech"] }};
const ASK_STOP = new Set(("show me find get give list search searching looking look want need needs i im i'm am a an the and or of in at for to on with within from by near " +
  "around based any all some role roles job jobs position positions opening openings opportunity opportunities career careers work working hiring hire firm firms " +
  "company companies org orgs organization organizations that are is there what which who where please like something interested into level type kind open available " +
  "currently my our me us you can could would should do does posted post listing listings investment investments investing alternative alternatives " +
  "space side team teams area areas located office offices us usa").split(" "));
const FIRM_GENERIC = new Set("management capital partners group investments investment advisors advisers associates asset alternatives global holdings company co llc lp inc corporation corp the of trust plc ag limited ltd fund funds financial".split(" "));
const FIRM_TOO_COMMON = new Set("general strategic public state city private first national american new bridge silver blue brown".split(" "));

let ASK_LEX = null;
const escRe = t => t.replace(/[.*+?^${{}}()|[\\]\\\\]/g, "\\\\$&");
function buildLexicon() {{
  const L = [];
  const add = (key, kind, val) => {{ key = key.toLowerCase().trim(); if (key) L.push({{ key, kind, val, re: new RegExp("(^|[^a-z0-9])" + escRe(key) + "(?=$|[^a-z0-9])", "g") }}); }};
  const firms = Object.keys((FILTERS.find(f => f.key === "company") || {{}})._labs || {{}});
  firms.forEach(name => {{
    const lower = name.toLowerCase();
    add(lower, "company", name);
    (FIRM_ALIASES[name] || []).forEach(a => add(a, "company", name));
    lower.split(/\\s*\\|\\s*/).forEach(part => {{
      const paren = part.match(/\\(([^)]+)\\)/);
      if (paren && !FIRM_GENERIC.has(paren[1].trim())) add(paren[1], "company", name);
      const base = part.replace(/\\([^)]*\\)/g, " ").replace(/[,.]/g, " ").trim();
      add(base, "company", name);
      const w = base.split(/\\s+/);
      while (w.length > 1 && FIRM_GENERIC.has(w[w.length - 1])) w.pop();
      if (w[0] === "the" && w.length > 1) w.shift();
      const short = w.join(" ");
      if (short !== base && short.length >= 3 && !FIRM_TOO_COMMON.has(short)) add(short, "company", name);
    }});
  }});
  const metros = Object.keys((FILTERS.find(f => f.key === "metro") || {{}})._labs || {{}});
  metros.forEach(m => {{
    if (/^Other |Remote/.test(m)) return;
    add(m, "metro", [m]);
    m.split(/\\s*[,\\/–]\\s*/).forEach(part => {{ if (part.length >= 3 && !/^(CT|NC|DC)$/.test(part)) add(part, "metro", [m]); }});
    (ASK_METRO_EXTRA[m] || []).forEach(a => add(a, "metro", [m]));
  }});
  Object.entries(ASK_REGIONS).forEach(([k, test]) => {{ const ms = metros.filter(test); if (ms.length) add(k, "metro", ms); }});
  Object.entries(ASK_CORE).forEach(([k, v]) => add(k, "core", v));
  Object.entries(ASK_TYPES).forEach(([k, v]) => add(k, "type", v));
  Object.entries(ASK_LEVELS).forEach(([k, v]) => add(k, "level", v));
  Object.entries(ASK_SIDE).forEach(([k, v]) => add(k, "side", v));
  Object.entries(ASK_NEW).forEach(([k, v]) => add(k, "new", v));
  ASK_FRAM.forEach(k => add(k, "fram", true));
  Object.entries(ASK_PHRASES).forEach(([k, v]) => add(k, "phrase", v));
  Object.entries(ASK_FUNCTIONS).forEach(([k, v]) => add(k, "function", v));
  // longest phrase first, so "new york" beats "new" and "senior associate" beats "senior"
  L.sort((a, b) => b.key.length - a.key.length);
  return L;
}}

function parseAsk(text) {{
  ASK_LEX = ASK_LEX || buildLexicon();
  const p = {{ core: [], functions: new Set(), types: new Set(), levels: new Set(), metros: new Set(), companies: new Set(), side: new Set(), newRange: 0, fram: false, terms: [], words: [] }};
  let q = " " + text.toLowerCase().replace(/[’‘]/g, "'").replace(/[“”"]/g, " ").replace(/\\s+/g, " ") + " ";
  for (const e of ASK_LEX) {{
    e.re.lastIndex = 0;
    if (!e.re.test(q)) continue;
    e.re.lastIndex = 0;
    q = q.replace(e.re, "$1 ");
    if (e.kind === "company") p.companies.add(e.val);
    else if (e.kind === "metro") e.val.forEach(m => p.metros.add(m));
    else if (e.kind === "core") {{ if (!p.core.some(c => c.val === e.val)) p.core.push({{ val: e.val, key: e.key }}); }}
    else if (e.kind === "type") p.types.add(e.val);
    else if (e.kind === "level") e.val.forEach(l => p.levels.add(l));
    else if (e.kind === "side") p.side.add(e.val);
    else if (e.kind === "new") p.newRange = Math.max(p.newRange, e.val);
    else if (e.kind === "fram") p.fram = true;
    else if (e.kind === "phrase") {{ p.terms.push(e.val); p.words.push(e.key); }}
    else if (e.kind === "function") p.functions.add(e.val);
  }}
  q.split(/[^a-z0-9+#&'-]+/).map(t => t.replace(/^['-]+|['-]+$/g, "")).filter(t => t.length >= 2 && !ASK_STOP.has(t)).forEach(t => {{
    const alts = [t]; if (t.length > 3 && t.endsWith("s")) alts.push(t.slice(0, -1));
    p.terms.push(alts); p.words.push(t);
  }});
  // "private equity roles at pensions" / "credit roles at Blackstone": the asset class becomes words in the title
  p.sectors = new Set();
  p.core.forEach(c => {{
    if (p.types.size || p.companies.size) {{ p.terms.push(ASK_CORE_WORDS[c.val]); p.words.push(c.key); }}
    else p.sectors.add(c.val);
  }});
  return p;
}}

function setPicks(key, vals) {{
  const f = FILTERS.find(x => x.key === key);
  if (!f || !selected[key]) return [];
  const ok = [...vals].filter(v => f._labs[v]);
  ok.forEach(v => {{ selected[key].add(v); f._labs[v]._cb.checked = true; }});
  return ok;
}}
const matchedRows = () => Array.from(tableBody.rows).filter(r => r._match);

function runAsk(text) {{
  text = (text || "").trim();
  // each question starts from a clean board, like a new turn in a chat
  FILTERS.forEach(f => f._reset && f._reset());
  sideSel.clear(); framOnly = false; window.setNewRange(0);
  textTerms = []; textAny = false; textLabel = "";
  if (!text) {{ askReply.hidden = true; askSuggest.hidden = false; filterTable(); return; }}
  const p = parseAsk(text);
  const sectors = setPicks("sector", [...p.sectors, ...p.types]), functions = setPicks("function", p.functions);
  p.side.forEach(v => sideSel.add(v));
  framOnly = p.fram;
  if (p.newRange) window.setNewRange(p.newRange);
  const levels = setPicks("seniority", p.levels), metros = setPicks("metro", p.metros), companies = setPicks("company", p.companies);
  textTerms = p.terms.map(g => g.map(a => {{
    a = a.trim();
    if (a.length > 3) return h => h.includes(a);
    const re = new RegExp("(^|[^a-z0-9])" + escRe(a) + "(?=$|[^a-z0-9])");
    return h => re.test(h);
  }}));
  textLabel = p.words.join(" ");
  filterTable();
  // nothing found: loosen the question one step at a time and say so in the reply
  let relaxed = "";
  if (!matchedRows().length && textTerms.length > 1) {{ textAny = true; filterTable(); if (matchedRows().length) relaxed = "any"; }}
  const structured = sectors.length || functions.length || sideSel.size || framOnly || newRange || levels.length || metros.length || companies.length;
  if (!matchedRows().length && textTerms.length && structured) {{
    const keep = [textTerms, textAny, textLabel];
    textTerms = []; textAny = false; filterTable();
    if (matchedRows().length) relaxed = "dropped:" + keep[2];
    else {{ [textTerms, textAny, textLabel] = keep; filterTable(); }}
  }}
  showReply(text, p, {{ levels, metros, companies }}, relaxed);
}}

function showReply(text, p, picked, relaxed) {{
  const rows = matchedRows(), n = rows.length, orgs = new Set(rows.map(r => r.dataset.company)).size;
  const parts = [...p.sectors, ...p.functions, ...p.types, ...picked.levels, ...picked.companies];
  if (picked.metros.length) parts.push(picked.metros.length > 3 ? picked.metros.length + " locations" : picked.metros.join(" / "));
  p.side.forEach(v => parts.push(v === "LP" ? "Allocator / LP" : "Direct / GP"));
  if (p.newRange) parts.push("posted in the past " + p.newRange + " days");
  if (p.fram) parts.push("Featured Positions");
  if (textTerms.length) parts.push("“" + textLabel + "”");
  const dropped = (relaxed || "").startsWith("dropped:") ? relaxed.slice(8) : "";
  askReply.innerHTML = "";
  const qb = document.createElement("div"); qb.className = "ask-q"; qb.textContent = text;
  const ab = document.createElement("div"); ab.className = "ask-a";
  const dot = document.createElement("span"); dot.className = "dot"; dot.textContent = "✦";
  const body = document.createElement("span");
  const add = (t, bold) => {{ const el = document.createElement(bold ? "b" : "span"); el.textContent = t; body.appendChild(el); }};
  if (n) {{
    add("Found "); add(n + (n === 1 ? " role" : " roles"), true);
    add(" at " + orgs + (orgs === 1 ? " organization" : " organizations"));
    if (parts.length) add(" for " + parts.join(" · "));
    if (dropped) add(". None mention “" + dropped + "”, so these are all of them.");
    else add(textAny ? ". No role matched every word, so these match at least one." : ". Adjust the filters below to refine.");
  }} else {{
    add("No roles match " + (parts.length ? parts.join(" · ") : "that") + ". Try fewer words, a nearby city, or remove a filter below.");
  }}
  const undo = document.createElement("button"); undo.type = "button"; undo.className = "undo"; undo.textContent = "Clear";
  undo.addEventListener("click", () => {{ searchBox.value = ""; clearEverything(); searchBox.focus(); }});
  body.appendChild(document.createTextNode(" ")); body.appendChild(undo);
  ab.appendChild(dot); ab.appendChild(body);
  askReply.appendChild(qb); askReply.appendChild(ab); askReply.hidden = false;
  askSuggest.hidden = true;   // like a chat: examples until the first question, then the answer
}}

askForm.addEventListener("submit", e => {{ e.preventDefault(); runAsk(searchBox.value); }});
searchBox.addEventListener("input", () => {{
  // emptying the box (or its ✕) drops the keywords from the last question; the other filters stay until changed
  if (!searchBox.value.trim() && (textTerms.length || !askReply.hidden)) {{ textTerms = []; textAny = false; textLabel = ""; askReply.hidden = true; askSuggest.hidden = false; filterTable(); }}
}});
document.querySelectorAll("#askSuggest button[data-q]").forEach(b => b.addEventListener("click", () => {{ searchBox.value = b.dataset.q; runAsk(b.dataset.q); }}));
buildFilters();
buildPills();
buildNewJobs();

// ── Inquire: opens the inquiry window for that role (preview only; nothing is sent or stored) ──
(function() {{
  const dlg = document.getElementById("inquiry"), form = document.getElementById("iqForm"), done = document.getElementById("iqDone");
  if (!dlg || typeof dlg.showModal !== "function") return;
  const close = () => dlg.close();
  document.addEventListener("click", e => {{
    const b = e.target.closest(".feat-inquire");
    if (!b) return;
    e.preventDefault(); e.stopPropagation();
    form.reset(); form.hidden = false; done.hidden = true;
    document.getElementById("iqRole").textContent = (b.dataset.title || "") + (b.dataset.firm ? " · " + b.dataset.firm : "");
    dlg.showModal(); form.querySelector("input[name=name]").focus();
  }});
  form.addEventListener("submit", e => {{
    e.preventDefault();
    if (!form.checkValidity()) {{ form.reportValidity(); return; }}
    form.hidden = true; done.hidden = false; document.getElementById("iqOk").focus();   // nothing leaves the page
  }});
  ["iqClose", "iqCancel", "iqOk"].forEach(id => document.getElementById(id).addEventListener("click", close));
  dlg.addEventListener("click", e => {{ if (e.target === dlg) close(); }});   // click outside the box
}})();

// ── List / Cards toggle ──
const layoutToggle = document.createElement("span");
layoutToggle.id = "layoutToggle"; layoutToggle.className = "seg"; layoutToggle.setAttribute("role", "group"); layoutToggle.setAttribute("aria-label", "Layout");
[["list", "List"], ["cards", "Cards"]].forEach(([v, label]) => {{
  const b = document.createElement("button"); b.type = "button"; b.className = "pill"; b.dataset.l = v; b.textContent = label;
  b.addEventListener("click", () => setLayout(v)); layoutToggle.appendChild(b);
}});
function applyLayout() {{
  const list = effectiveLayout() === "list";
  document.getElementById("jobsTable").classList.toggle("list", list);
  document.body.classList.toggle("list-layout", list);
}}
function setLayout(v, render = true) {{
  layout = v;
  applyLayout();
  layoutToggle.querySelectorAll(".pill").forEach(b => {{ const on = b.dataset.l === v; b.classList.toggle("active", on); b.setAttribute("aria-pressed", on); }});
  if (!render) return;
  try {{ localStorage.setItem("fram_layout", v); }} catch (e) {{}}
  page = 1; renderPage(false);
}}
setLayout(layout, false);   // apply the remembered choice before the first render

// ── Show / hide the Date Posted column (hidden by default) ──
(function() {{
  const table = document.getElementById("jobsTable");
  const btn = document.createElement("button"); btn.type = "button"; btn.id = "dateToggle"; btn.textContent = "Show date posted";
  btn.addEventListener("click", () => {{
    const hidden = table.classList.toggle("hide-date");
    btn.classList.toggle("active", !hidden);
    btn.textContent = hidden ? "Show date posted" : "Hide date posted";
  }});
  filterBar.appendChild(btn);
}})();

// ── Small "New" bubble on roles posted in the past 7 days (measured from the visitor's date) ──
Array.from(tableBody.rows).forEach(r => {{
  if (r.dataset.company === undefined || !inRange(r, 7)) return;
  const tag = document.createElement("span"); tag.className = "row-new"; tag.textContent = "New"; tag.title = "Posted in the past 7 days";
  r.cells[0].insertBefore(tag, r.cells[0].firstChild);
}});
if (location.hash === "#directory") setView("dir"); else if (location.hash === "#featured") setView("featured"); else filterTable();

// ── Column sort ──
let sortCol = 3, sortAsc = false;   // rows arrive newest first: show that on the Date posted header
document.querySelector('th[data-col="3"]').classList.add("desc");

document.querySelectorAll("th[data-col]").forEach(th => {{
  th.addEventListener("click", () => {{
    const col = parseInt(th.dataset.col);
    if (sortCol === col) {{
      sortAsc = !sortAsc;
    }} else {{
      sortCol = col; sortAsc = true;
    }}
    document.querySelectorAll("th").forEach(t => t.classList.remove("asc", "desc"));
    th.classList.add(sortAsc ? "asc" : "desc");
    sortTableByCol(col, sortAsc);
  }});
}});

function sortTableByCol(col, asc) {{
  const rows = Array.from(tableBody.rows);
  const key = (r, c) => {{ const cell = r.cells[c], v = (cell.dataset.sort !== undefined ? cell.dataset.sort : cell.textContent).trim().toLowerCase();
                           return v === "not specified" || v === "not classified" ? "" : v; }};
  const firmAZ = (a, b) => key(a, 1).localeCompare(key(b, 1));
  const newest = (a, b) => key(b, 3).localeCompare(key(a, 3));
  rows.sort((a, b) => {{
    const ta = key(a, col), tb = key(b, col);
    if (!ta !== !tb) return ta ? -1 : 1;   // blanks (no date, no seniority …) stay at the bottom either way
    const d = asc ? ta.localeCompare(tb) : tb.localeCompare(ta);
    if (d) return d;
    // ties: company A-Z (or, when sorting by company, newest first)
    return col === 1 ? newest(a, b) : firmAZ(a, b);
  }});
  rows.forEach(r => tableBody.appendChild(r));
  page = 1;
  renderPage(false);
}}
</script>

</body>
</html>
"""

    with open(HTML_PATH, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Dashboard saved → {HTML_PATH}")


def overview_stats(jobs: list[dict], today=None) -> dict:
    """Numbers for the Dashboard page (overview.html), from the public jobs. Recency is counted from the
    build date (the page is rebuilt every refresh); roles without a readable posted date count only in the total."""
    from collections import Counter
    today = today or datetime.now(timezone.utc).date()
    def age(j):
        try:
            return (today - datetime.strptime((j.get("date_posted") or "")[:10], "%Y-%m-%d").date()).days
        except ValueError:
            return None
    ages = [age(j) for j in jobs]
    firms = Counter(j.get("firm") or j["company"] for j in jobs)
    sectors = Counter((j.get("org_sector") or "Not classified") for j in jobs)
    functions = Counter(j.get("function") or function_label(j.get("title", "")) for j in jobs)
    sides = Counter({"LP": "Allocator / LP", "GP": "Direct / GP"}.get(side_for(j), "Not classified") for j in jobs)
    firm_sector = {}
    for j in jobs:                       # a firm sits under its most common sector
        firm_sector.setdefault(j.get("firm") or j["company"], Counter())[j.get("org_sector") or "Not classified"] += 1
    by_sector = {}
    for f, c in firm_sector.items():
        by_sector.setdefault(c.most_common(1)[0][0], []).append((f, firms[f]))
    return {
        "firms": len(firms), "roles": len(jobs),
        "new7": sum(1 for a in ages if a is not None and -1 <= a <= 7),
        "new30": sum(1 for a in ages if a is not None and -1 <= a <= 30),
        "sectors": sectors.most_common(), "functions": [(f, functions.get(f, 0)) for f in FUNCTIONS],
        "sides": [(k, sides.get(k, 0)) for k in ("Allocator / LP", "Direct / GP", "Not classified") if sides.get(k)],
        "orgs": {k: sorted(v, key=lambda x: x[0].lower()) for k, v in by_sector.items()},
    }


def _bars_html(title: str, rows: list[tuple], total: int) -> str:
    """Ranked horizontal bars, one hue; each bar's length is its share of all roles (a full track = 100%),
    with the count and share written beside it (no legend needed)."""
    pct = lambda n: (f"{n / total * 100:.0f}%" if n / total >= .005 else "<1%") if total and n else "0%"
    items = "".join(
        f'<li title="{escape(label)}: {n} roles ({pct(n)})">'
        f'<span class="bl">{escape(label)}</span>'
        f'<span class="bt"><span class="bf" style="width:{(n / total * 100 if total else 0):.1f}%"></span></span>'
        f'<span class="bv">{n}<small>{pct(n)}</small></span></li>'
        for label, n in rows)
    return (f'<section class="card"><h2>{escape(title)}</h2><ul class="bars">{items}</ul>'
            '<div class="scale" aria-hidden="true"><span>0%</span><span>50%</span><span>100% of roles</span></div></section>')


def generate_overview_html(jobs: list[dict]) -> None:
    st = overview_stats(jobs)
    updated = datetime.now().strftime("%B %d, %Y")
    core = ["Private Equity", "Growth Equity", "Venture Capital", "Private Credit", "Multi-strategy Alternatives"]
    rank = lambda s: (core.index(s) if s in core else 50 if s != "Not classified" else 99, s)
    org_blocks = "".join(
        f'<div class="og"><h3>{escape(sec)} <span>{len(st["orgs"][sec])}</span></h3><ul>'
        + "".join(f'<li><span>{escape(f)}</span><b>{n}</b></li>' for f, n in st["orgs"][sec]) + '</ul></div>'
        for sec in sorted(st["orgs"], key=rank))
    tiles = "".join(f'<div class="tile"><div class="k">{label}</div><div class="v">{value:,}</div></div>' for label, value in (
        ("Organizations represented", st["firms"]), ("Active roles", st["roles"]),
        ("Posted in the past 7 days", st["new7"]), ("Posted in the past 30 days", st["new30"]),
        ("Featured positions", len(fram_picks_for(jobs)))))
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Dashboard — Alternative Investment Jobs</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:opsz,wght@9..40,400;9..40,500;9..40,600;9..40,700&family=Manrope:wght@600;700&display=swap" rel="stylesheet">
<style>
  :root {{ --ink: #252236; --ink-2: #5b5266; --muted: #868292; --purple: #7545bf; --purple-50: #f7f2ff; --line: #e9e6ee; --bg: #f8f8fb;
           --white: #fff; --track: #f1eef6; --deep: #1c142b; --font-display: "Manrope", "DM Sans", system-ui, sans-serif; --font-body: "DM Sans", system-ui, sans-serif; }}
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: var(--font-body); background: var(--bg); color: var(--ink); font-size: 14px; -webkit-font-smoothing: antialiased; }}
  a {{ color: var(--purple); text-decoration: none; }}
  header {{ background: var(--deep); padding: 0 2.4rem; }}
  .hi {{ max-width: 1200px; margin: 0 auto; height: 64px; display: flex; align-items: center; gap: 1.2rem; }}
  .hi img.ic {{ height: 19px; }} .hi img.fr {{ height: 22px; }} .hi .div {{ width: 1px; height: 20px; background: rgba(255,255,255,.22); }}
  .hi .back {{ margin-left: auto; font-size: .78rem; font-weight: 600; color: #fff; border: 1px solid rgba(255,255,255,.25); border-radius: 999px; padding: .42rem .9rem; }}
  .hi .back:hover {{ background: rgba(255,255,255,.08); }}
  main {{ max-width: 1200px; margin: 0 auto; padding: 2rem 2.4rem 3rem; }}
  .eyebrow {{ font-size: .68rem; font-weight: 700; letter-spacing: .17em; text-transform: uppercase; color: var(--purple); }}
  h1 {{ font-family: var(--font-display); font-size: 1.7rem; font-weight: 700; letter-spacing: -.03em; margin: 0 0 .3rem; }}
  .lede {{ color: var(--ink-2); max-width: 720px; line-height: 1.55; }}
  .tiles {{ display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: .9rem; margin: 1.5rem 0 1.1rem; }}
  .tile {{ background: var(--white); border: 1px solid var(--line); border-radius: 10px; padding: 1.1rem 1.2rem; }}
  .tile .k {{ font-size: .76rem; color: var(--muted); }}
  .tile .v {{ font-family: var(--font-display); font-size: 1.9rem; font-weight: 700; letter-spacing: -.02em; margin-top: .25rem; }}
  .grid3 {{ display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: .9rem; align-items: start; }}
  .stack {{ display: flex; flex-direction: column; gap: .9rem; }}
  .card {{ background: var(--white); border: 1px solid var(--line); border-radius: 10px; padding: 1.15rem 1.25rem; }}
  .card h2 {{ font-family: var(--font-display); font-size: .95rem; font-weight: 700; margin-bottom: .8rem; }}
  .bars {{ list-style: none; display: flex; flex-direction: column; gap: .5rem; }}
  .bars li {{ display: grid; grid-template-columns: minmax(0, 14rem) minmax(0, 1fr) 4.4rem; align-items: center; gap: .7rem; font-size: .78rem; }}
  .bl {{ color: var(--ink-2); line-height: 1.3; }}
  .bt {{ height: 10px; background: var(--track); border-radius: 0 4px 4px 0; }}
  .bf {{ display: block; height: 100%; min-width: 2px; background: var(--purple); border-radius: 0 4px 4px 0; }}
  .bars li:hover .bf {{ background: #5e349f; }}
  .bv {{ text-align: right; font-weight: 600; font-variant-numeric: tabular-nums; }}
  .bv small {{ color: var(--muted); font-weight: 400; margin-left: .35rem; }}
  .scale {{ display: grid; grid-template-columns: minmax(0, 14rem) minmax(0, 1fr) 4.4rem; gap: .7rem; margin-top: .55rem; font-size: .66rem; color: var(--muted); }}
  .scale span:nth-child(1) {{ grid-column: 2; grid-row: 1; justify-self: start; }}
  .scale span:nth-child(2) {{ grid-column: 2; grid-row: 1; justify-self: center; }}
  .scale span:nth-child(3) {{ grid-column: 2; grid-row: 1; justify-self: end; }}
  .orgs {{ margin-top: .9rem; }}
  .orgs .cols {{ columns: 3 260px; column-gap: 1.6rem; }}
  .og {{ break-inside: avoid; margin-bottom: 1rem; }}
  .og h3 {{ font-size: .66rem; text-transform: uppercase; letter-spacing: .15em; color: var(--muted); font-weight: 700; padding-bottom: .4rem;
           border-bottom: 1px solid var(--line); margin-bottom: .3rem; }}
  .og h3 span {{ color: var(--purple); margin-left: .3rem; }}
  .og ul {{ list-style: none; }}
  .og li {{ display: flex; justify-content: space-between; gap: .6rem; padding: .22rem 0; font-size: .8rem; }}
  .og li b {{ font-weight: 500; color: var(--muted); font-variant-numeric: tabular-nums; }}
  footer {{ margin-top: 1.6rem; color: var(--muted); font-size: .72rem; }}
  @media (max-width: 960px) {{ .tiles {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }} .grid3 {{ grid-template-columns: minmax(0, 1fr); }} }}
  @media (max-width: 560px) {{ .tiles {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} header {{ padding: 0 1rem; }} main {{ padding: 1.3rem 1rem 2rem; }} .bars li, .scale {{ grid-template-columns: minmax(0, 8.5rem) minmax(0, 1fr) 4rem; }}
                               .tile .v {{ font-size: 1.5rem; }} }}
</style>
</head>
<body>
<header><div class="hi">
  <img class="ic" src="assets/iconnections_logo_white.png" alt="iConnections" />
  <span class="div"></span>
  <img class="fr" src="https://raw.githubusercontent.com/fram-marketplace/allocator-jobs/main/Fram_F_Logo_WhitePNG%20(1).png" alt="FRAM Partners" />
  <a class="back" href="dashboard.html">&larr; Back to jobs</a>
</div></header>
<main>
  <h1>Alternative Investment Jobs Dashboard</h1>
  <p class="lede">Organization and open role statistics, as of {updated}.</p>
  <div class="tiles">{tiles}</div>
  <div class="grid3">
    {_bars_html("Roles by sector", st["sectors"], st["roles"])}
    <div class="stack">
      {_bars_html("Roles by function", st["functions"], st["roles"])}
      {_bars_html("Allocator (LP) vs direct (GP)", st["sides"], st["roles"])}
    </div>
  </div>
  <section class="card orgs"><h2>Organizations represented <span style="color:var(--muted);font-weight:500;">&middot; {st["firms"]}</span></h2>
    <div class="cols">{org_blocks}</div>
  </section>
  <footer>Grouped by each organization's main sector; numbers are open roles. Updated {updated}.</footer>
</main>
</body>
</html>
"""
    with open(OVERVIEW_PATH, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Overview saved → {OVERVIEW_PATH}")


def generate_admin_html(jobs: list[dict]) -> None:
    hidden  = load_hidden_jobs()
    updated = datetime.now().strftime("%B %d, %Y at %I:%M %p")
    fram_map = {_norm_url(u): c for u, c in load_fram_picks()}

    rows = []
    for j in jobs:
        raw_date  = j["date_posted"] or ""
        url       = escape(j["url"])
        title_cell = (
            f'<a href="{url}" target="_blank" rel="noopener">{escape(j["title"])}</a>'
            if url else escape(j["title"])
        )
        source  = escape(j.get("source") or "")
        is_hidden = j["url"].lower().rstrip("/") in hidden
        row_style = ' style="opacity:.4"' if is_hidden else ""
        hide_btn  = (
            f'<button class="hide-btn" data-url="{url}" onclick="hideJob(this)">'
            f'{"Unhide" if is_hidden else "Hide"}</button>'
        )
        date_added = escape(j.get("date_added") or "")
        pick_blurb = fram_map.get(_norm_url(j["url"]))
        # Featured Positions: one tick box; an existing internal note in the file is carried along on save
        pick_cells = (
            f'<td style="text-align:center;"><input type="checkbox" class="pick-cb" data-url="{url}" data-note="{escape(pick_blurb or "")}"'
            f'{" checked" if pick_blurb is not None else ""} aria-label="Featured position"></td>'
        )
        rows.append(
            f'<tr{row_style}>'
            f'<td>{title_cell}</td>'
            f'<td>{escape(j["company"])}</td>'
            f'<td>{escape(j["location"])}</td>'
            f'<td>{escape(raw_date)}</td>'
            f'<td>{date_added}</td>'
            f'<td>{escape(j["job_type"])}</td>'
            f'<td><span class="source-tag">{source}</span></td>'
            f'<td>{hide_btn}</td>'
            f'{pick_cells}'
            f'</tr>'
        )
    rows_html = "\n".join(rows)
    fram_order = json.dumps([u for u, _ in load_fram_picks()])

    admin_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Admin — Allocator Jobs</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=Source+Serif+4:wght@300;400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {{
    --navy:     #14161f;
    --burgundy: #000000;
    --cream:    #f7f5f1;
    --border:   #e4e4e7;
    --muted:    #6b6f80;
    --font-display: "Source Serif 4", Georgia, serif;
    --font-body:    "Inter", system-ui, sans-serif;
  }}
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: var(--font-body); background: #fff; color: var(--navy); min-height: 100vh; }}
  a {{ color: var(--burgundy); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}

  /* Password gate */
  #gate {{
    position: fixed; inset: 0; background: var(--navy);
    display: flex; align-items: center; justify-content: center; z-index: 999;
  }}
  #gate-box {{
    background: #fff; padding: 2.5rem 2rem; width: 340px; text-align: center;
  }}
  #gate-box h2 {{ font-family: var(--font-display); font-size: 1.4rem; font-weight: 400; margin-bottom: .4rem; color: var(--navy); }}
  #gate-box p  {{ font-size: .8rem; color: var(--muted); margin-bottom: 1.5rem; }}
  #gate-box input {{
    width: 100%; padding: .6rem .8rem; border: 1px solid var(--border);
    font-family: var(--font-body); font-size: .9rem; margin-bottom: .8rem; outline: none;
  }}
  #gate-box input:focus {{ border-color: var(--navy); }}
  #gate-box button {{
    width: 100%; padding: .65rem; background: var(--navy); color: #fff;
    border: none; font-family: var(--font-body); font-size: .85rem;
    font-weight: 500; cursor: pointer; letter-spacing: .04em;
  }}
  #gate-error {{ color: var(--burgundy); font-size: .8rem; margin-top: .6rem; display: none; }}

  /* Header */
  header {{ background: #000; color: #fff; padding: 1.1rem 2rem; }}
  .header-inner {{ max-width: 1300px; margin: 0 auto; display: flex; align-items: center; gap: 1.4rem; }}
  .header-inner .logo-fram {{ height: 32px; display: block; }}
  .header-inner .divider {{ width: 1px; height: 28px; background: #444; }}
  .header-inner .logo-ic {{ height: 26px; display: block; }}
  .hero {{ max-width: 1300px; margin: 0 auto; padding: 2.6rem 2rem 1rem; }}
  .hero .eyebrow {{ font-size: .72rem; font-weight: 600; letter-spacing: .14em; text-transform: uppercase; color: var(--muted); }}
  .hero h1 {{ font-family: var(--font-display); font-size: 2.4rem; font-weight: 500; letter-spacing: -.02em; margin-top: .7rem; }}
  .hero .sub {{ font-size: .85rem; color: var(--muted); margin-top: .5rem; }}
  .admin-badge {{
    display: inline-block; border: 1.5px solid #000; color: #000;
    font-size: .65rem; font-weight: 700; letter-spacing: .12em;
    padding: .15rem .5rem; margin-left: .8rem; vertical-align: middle; border-radius: 4px;
  }}

  /* Main */
  main {{ max-width: 1300px; margin: 0 auto; padding: 1.5rem 2rem; }}

  /* Notice */
  .notice {{
    background: var(--cream); border: 1px solid var(--border); border-left: 3px solid #000; border-radius: 6px;
    padding: .8rem 1rem; font-size: .82rem; margin-bottom: 1.5rem; color: var(--navy);
  }}
  .notice code {{
    background: #fff; padding: .1rem .3rem; font-size: .8rem; font-family: monospace;
  }}

  /* Toolbar */
  .toolbar {{ display: flex; gap: .6rem; align-items: center; margin-bottom: 1rem; flex-wrap: wrap; }}
  .toolbar input {{
    flex: 1; min-width: 200px; padding: .45rem .8rem;
    border: 1px solid var(--border); font-family: var(--font-body); font-size: .85rem; outline: none;
  }}
  .toolbar input:focus {{ border-color: var(--navy); }}

  /* Table */
  .table-wrap {{ overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; background: #fff; font-size: .85rem; }}
  th {{ background: #fff; color: var(--muted); padding: .75rem .8rem; text-align: left; font-weight: 600; font-size: .68rem; text-transform: uppercase; letter-spacing: .14em; white-space: nowrap; border-bottom: 1.5px solid #000; }}
  td {{ padding: .55rem .8rem; border-bottom: 1px solid var(--border); vertical-align: top; }}
  tr:hover td {{ background: var(--cream); }}

  .source-tag {{
    display: inline-block; padding: .15rem .5rem;
    font-size: .68rem; font-weight: 500;
    background: #fff; border: 1px solid var(--border); border-radius: 999px;
    color: var(--muted); white-space: nowrap;
  }}

  /* Sortable headers */
  th[data-col] {{ user-select: none; }}
  th[data-col]:hover {{ color: #000; }}
  th[data-col].asc  .sort-icon::after {{ content: " ▲"; opacity: .7; }}
  th[data-col].desc .sort-icon::after {{ content: " ▼"; opacity: .7; }}
  th[data-col] .sort-icon {{ font-size: .65rem; }}

  /* Hide button */
  .hide-btn {{
    padding: .25rem .7rem; font-size: .75rem; font-family: var(--font-body);
    cursor: pointer; border: 1px solid #000; background: #fff; border-radius: 999px;
    color: #000; font-weight: 500; white-space: nowrap;
  }}
  .hide-btn:hover {{ background: var(--burgundy); color: #fff; }}

  /* Add Job by URL panel */
  .add-job-panel {{
    background: #fff; border: 1px solid var(--border); border-radius: 10px;
    padding: 1.2rem 1.4rem; margin-bottom: 1.5rem; box-shadow: 0 8px 24px rgba(20,22,31,.05);
  }}
  .add-job-panel h3 {{
    font-family: var(--font-display); font-size: 1rem; font-weight: 500;
    margin-bottom: .8rem; color: var(--navy);
  }}
  .add-job-row {{ display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; }}
  .add-job-row input[type="url"] {{
    flex: 1; min-width: 260px; padding: .45rem .8rem;
    border: 1px solid var(--border); font-family: var(--font-body);
    font-size: .85rem; outline: none;
  }}
  .add-job-row input[type="url"]:focus {{ border-color: var(--navy); }}
  .add-job-row button {{
    padding: .45rem 1.2rem; background: var(--burgundy); color: #fff;
    border: none; font-family: var(--font-body); font-size: .82rem;
    font-weight: 500; cursor: pointer; letter-spacing: .04em; white-space: nowrap;
  }}
  .add-job-row button:disabled {{ opacity: .6; cursor: default; }}
  #addJobStatus {{ font-size: .78rem; color: var(--muted); margin-top: .5rem; }}

  /* Hidden URL panel */
  #hidden-panel {{
    display: none; position: fixed; bottom: 1.5rem; right: 1.5rem;
    background: var(--navy); color: #fff; padding: 1rem 1.2rem;
    max-width: 480px; font-size: .8rem; z-index: 100;
  }}
  #hidden-panel h4 {{ font-size: .85rem; margin-bottom: .5rem; }}
  #hidden-panel textarea {{
    width: 100%; height: 80px; font-family: monospace; font-size: .75rem;
    padding: .4rem; background: #0f172a; color: #a3e635; border: none; resize: none;
  }}
  #hidden-panel p {{ margin-top: .5rem; color: #94a3b8; font-size: .75rem; }}
  #hidden-panel button {{
    margin-top: .6rem; padding: .3rem .8rem; background: var(--burgundy);
    color: #fff; border: none; font-family: var(--font-body); font-size: .75rem; cursor: pointer;
  }}
</style>
</head>
<body>

<!-- Password gate -->
<div id="gate">
  <div id="gate-box">
    <h2>Admin Access</h2>
    <p>FRAM Partners — Internal Use Only</p>
    <input type="password" id="pw-input" placeholder="Password" onkeydown="if(event.key==='Enter')checkPw()" />
    <input type="password" id="token-input" placeholder="GitHub token" onkeydown="if(event.key==='Enter')checkPw()" style="margin-top:0" />
    <input type="password" id="anthropic-input" placeholder="Anthropic API key" onkeydown="if(event.key==='Enter')checkPw()" style="margin-top:.5rem" />
    <button onclick="checkPw()">Enter</button>
    <div id="gate-error">Incorrect password</div>
  </div>
</div>

<header>
  <div class="header-inner">
    <img class="logo-fram" src="https://raw.githubusercontent.com/fram-marketplace/allocator-jobs/main/Fram_F_Logo_WhitePNG%20(1).png" alt="FRAM Partners" />
    <span class="divider"></span>
    <img class="logo-ic" src="assets/iconnections_logo_white.png" alt="iConnections" />
  </div>
</header>
<div class="hero">
  <div class="eyebrow">Internal</div>
  <h1>Allocator Jobs <span class="admin-badge">ADMIN</span></h1>
  <div class="sub">Last updated: {updated} &nbsp;·&nbsp; {len(jobs)} total jobs (including hidden)</div>
</div>

<main>
  <div class="notice">
    Click <strong>Hide</strong> on any row to remove it from the public dashboard — it will update automatically in ~2 minutes.
    Click <strong>Unhide</strong> to restore it.
  </div>

  <!-- Add Job by URL -->
  <div class="add-job-panel">
    <h3>Add Job by URL</h3>
    <div class="add-job-row">
      <input type="url" id="jobUrlInput" placeholder="Paste job posting URL…" />
      <button id="addJobBtn" onclick="addJobByUrl()">Submit</button>
    </div>
    <div id="addJobStatus"></div>
    <div id="jobConfirmForm" style="display:none;margin-top:1rem;border-top:1px solid var(--border);padding-top:1rem;">
      <p style="font-size:.78rem;color:var(--muted);margin-bottom:.8rem;">Review and fill in any missing fields, then click Save.</p>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:.6rem;">
        <div>
          <label style="font-size:.72rem;font-weight:500;color:var(--muted);display:block;margin-bottom:.2rem;">Job Title *</label>
          <input type="text" id="cfTitle" style="width:100%;padding:.4rem .6rem;border:1px solid var(--border);font-family:var(--font-body);font-size:.82rem;outline:none;" />
        </div>
        <div>
          <label style="font-size:.72rem;font-weight:500;color:var(--muted);display:block;margin-bottom:.2rem;">Company *</label>
          <input type="text" id="cfCompany" style="width:100%;padding:.4rem .6rem;border:1px solid var(--border);font-family:var(--font-body);font-size:.82rem;outline:none;" />
        </div>
        <div>
          <label style="font-size:.72rem;font-weight:500;color:var(--muted);display:block;margin-bottom:.2rem;">Location</label>
          <input type="text" id="cfLocation" placeholder="e.g. New York, NY" style="width:100%;padding:.4rem .6rem;border:1px solid var(--border);font-family:var(--font-body);font-size:.82rem;outline:none;" />
        </div>
        <div>
          <label style="font-size:.72rem;font-weight:500;color:var(--muted);display:block;margin-bottom:.2rem;">Date Posted</label>
          <input type="text" id="cfDate" placeholder="YYYY-MM-DD" style="width:100%;padding:.4rem .6rem;border:1px solid var(--border);font-family:var(--font-body);font-size:.82rem;outline:none;" />
        </div>
      </div>
      <div style="margin-top:.8rem;display:flex;gap:.6rem;">
        <button onclick="confirmAddJob()" style="padding:.4rem 1.2rem;background:var(--navy);color:#fff;border:none;font-family:var(--font-body);font-size:.82rem;font-weight:500;cursor:pointer;">Save Job</button>
        <button onclick="cancelAddJob()" style="padding:.4rem 1rem;background:#fff;color:var(--muted);border:1px solid var(--border);font-family:var(--font-body);font-size:.82rem;cursor:pointer;">Cancel</button>
      </div>
    </div>
  </div>

  <div class="toolbar">
    <input type="text" id="adminSearch" placeholder="Search jobs…" oninput="filterAdmin()" />
    <button id="refreshBtn" onclick="triggerRefresh()" style="padding:.45rem 1.2rem;background:var(--navy);color:#fff;border:none;font-family:var(--font-body);font-size:.82rem;font-weight:500;cursor:pointer;letter-spacing:.04em;white-space:nowrap;">
      ↻ Refresh Jobs
    </button>
    <button id="savePicksBtn" onclick="savePicks()" style="padding:.45rem 1.2rem;background:#7c3aed;color:#fff;border:none;font-family:var(--font-body);font-size:.82rem;font-weight:500;cursor:pointer;white-space:nowrap;">&#9733; Save featured</button>
    <span id="pickCount" style="font-size:.78rem;color:var(--muted);"></span>
    <span id="refreshStatus" style="font-size:.78rem;color:var(--muted);"></span>
  </div>

  <div class="table-wrap">
    <table id="adminTable">
      <thead>
        <tr>
          <th data-col="0" style="cursor:pointer;" onclick="sortAdmin(0)">Title <span class="sort-icon"></span></th>
          <th data-col="1" style="cursor:pointer;" onclick="sortAdmin(1)">Company <span class="sort-icon"></span></th>
          <th data-col="2" style="cursor:pointer;" onclick="sortAdmin(2)">Location <span class="sort-icon"></span></th>
          <th data-col="3" style="cursor:pointer;" onclick="sortAdmin(3)">Date Posted <span class="sort-icon"></span></th>
          <th data-col="4" style="cursor:pointer;" onclick="sortAdmin(4)">Date Added <span class="sort-icon"></span></th>
          <th data-col="5">Type</th>
          <th data-col="6">Source</th>
          <th>Action</th>
          <th title="Show in Featured Positions on the public board (no limit)">Featured</th>
        </tr>
      </thead>
      <tbody id="adminBody">
        {rows_html}
      </tbody>
    </table>
  </div>
</main>

<!-- Toast notification -->
<div id="toast" style="display:none;position:fixed;bottom:1.5rem;right:1.5rem;background:var(--navy);color:#fff;padding:.8rem 1.2rem;font-size:.82rem;font-family:var(--font-body);z-index:200;max-width:360px;"></div>

<script>
// ── Password gate ──
const ADMIN_PW = "fram2024";
function checkPw() {{
  const val   = document.getElementById("pw-input").value;
  const token = document.getElementById("token-input").value.trim();
  if (val === ADMIN_PW) {{
    document.getElementById("gate").style.display = "none";
    sessionStorage.setItem("admin_auth", "1");
    if (token) sessionStorage.setItem("gh_token", token);
    const anthropicKey = document.getElementById("anthropic-input").value.trim();
    if (anthropicKey) sessionStorage.setItem("anthropic_key", anthropicKey);
  }} else {{
    document.getElementById("gate-error").style.display = "block";
  }}
}}
// Auto-unlock if already authenticated this session AND Anthropic key is present
if (sessionStorage.getItem("admin_auth") === "1" && sessionStorage.getItem("anthropic_key")) {{
  document.getElementById("gate").style.display = "none";
}}

// ── Search ──
function filterAdmin() {{
  const q = document.getElementById("adminSearch").value.toLowerCase();
  Array.from(document.getElementById("adminBody").rows).forEach(row => {{
    row.style.display = !q || row.textContent.toLowerCase().includes(q) ? "" : "none";
  }});
}}

// ── Toast helper ──
function showToast(msg, color) {{
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.style.background = color || "var(--navy)";
  t.style.display = "block";
  setTimeout(() => t.style.display = "none", 4000);
}}

// ── GitHub API helpers ──
const REPO = "fram-marketplace/allocator-jobs";
function ghHeaders() {{
  return {{
    "Authorization": "Bearer " + (sessionStorage.getItem("gh_token") || ""),
    "Accept": "application/vnd.github+json",
    "Content-Type": "application/json",
  }};
}}

async function getFileSha() {{
  const r = await fetch(`https://api.github.com/repos/${{REPO}}/contents/hidden_jobs.txt`, {{ headers: ghHeaders() }});
  if (!r.ok) return {{ sha: null, content: "" }};
  const d = await r.json();
  return {{ sha: d.sha, content: atob(d.content.replace(/\\n/g,"")) }};
}}

async function updateHiddenFile(newContent, sha) {{
  const body = {{ message: "Update hidden jobs", content: btoa(newContent), branch: "main" }};
  if (sha) body.sha = sha;
  const r = await fetch(`https://api.github.com/repos/${{REPO}}/contents/hidden_jobs.txt`, {{
    method: "PUT", headers: ghHeaders(), body: JSON.stringify(body),
  }});
  return r.ok;
}}

async function triggerWorkflow() {{
  const r = await fetch(
    `https://api.github.com/repos/${{REPO}}/actions/workflows/refresh.yml/dispatches`,
    {{ method: "POST", headers: ghHeaders(), body: JSON.stringify({{ ref: "main" }}) }}
  );
  return r.status === 204;
}}

// ── Hide job (fully automatic) ──
async function hideJob(btn) {{
  const url = btn.dataset.url;
  const row = btn.closest("tr");
  const hiding = btn.textContent.trim() === "Hide";
  btn.disabled = true;
  btn.textContent = "…";

  const {{ sha, content }} = await getFileSha();
  const lines = content.split("\\n").map(l => l.trim()).filter(l => l && !l.startsWith("#"));

  let newLines;
  if (hiding) {{
    if (!lines.includes(url)) lines.push(url);
    newLines = lines;
  }} else {{
    newLines = lines.filter(l => l !== url);
  }}

  const ok = await updateHiddenFile(newLines.join("\\n") + (newLines.length ? "\\n" : ""), sha);
  if (!ok) {{
    showToast("Failed to update hidden_jobs.txt — check your token.", "#b91c1c");
    btn.disabled = false;
    btn.textContent = hiding ? "Hide" : "Unhide";
    return;
  }}

  row.style.opacity = hiding ? "0.4" : "";
  btn.textContent   = hiding ? "Unhide" : "Hide";
  btn.disabled      = false;

  // Trigger a dashboard refresh automatically
  const triggered = await triggerWorkflow();
  showToast(
    hiding
      ? (triggered ? "✓ Job hidden — dashboard refreshing (~2 min)" : "✓ Job hidden (refresh failed — try the Refresh button)")
      : (triggered ? "✓ Job restored — dashboard refreshing (~2 min)" : "✓ Job restored (refresh failed — try the Refresh button)"),
    hiding ? "#1b2232" : "#166534"
  );
}}

// ── Featured Positions: tick roles, then Save featured (no limit; shown in file order, new ones at the end) ──
const FRAM_ORDER = {fram_order};
const FRAM_FILE = "data/fram_selections.csv";
function _pickRows() {{ return Array.from(document.querySelectorAll("#adminBody tr")).filter(r => r.querySelector(".pick-cb")); }}
function updatePickCount() {{
  const n = _pickRows().filter(r => r.querySelector(".pick-cb").checked).length;
  document.getElementById("pickCount").textContent = n + " featured";
}}
document.addEventListener("change", e => {{
  if (e.target.classList && e.target.classList.contains("pick-cb")) updatePickCount();
}});
updatePickCount();
const _csvq = v => '"' + String(v).replace(/\s+/g, " ").trim().replace(/"/g, '""') + '"';
async function savePicks() {{
  const picked = _pickRows().filter(r => r.querySelector(".pick-cb").checked)
    .map(r => ({{ url: r.querySelector(".pick-cb").dataset.url, note: r.querySelector(".pick-cb").dataset.note || "" }}));
  const byUrl = Object.fromEntries(picked.map(p => [p.url.toLowerCase().replace(/\/+$/, ""), p]));
  const norm = u => u.toLowerCase().replace(/\/+$/, "");
  const ordered = [];
  FRAM_ORDER.forEach(u => {{ const p = byUrl[norm(u)]; if (p && !ordered.includes(p)) ordered.push(p); }});
  picked.forEach(p => {{ if (!ordered.includes(p)) ordered.push(p); }});
  const text = "url,comment\\n" + ordered.map(p => _csvq(p.url) + "," + _csvq(p.note)).join("\\n") + (ordered.length ? "\\n" : "");
  const btn = document.getElementById("savePicksBtn"); btn.disabled = true;
  const g = await fetch(`https://api.github.com/repos/${{REPO}}/contents/${{FRAM_FILE}}`, {{ headers: ghHeaders() }});
  const sha = g.ok ? (await g.json()).sha : null;
  const body = {{ message: "Update Featured Positions", content: btoa(unescape(encodeURIComponent(text))), branch: "main" }};
  if (sha) body.sha = sha;
  const r = await fetch(`https://api.github.com/repos/${{REPO}}/contents/${{FRAM_FILE}}`, {{ method: "PUT", headers: ghHeaders(), body: JSON.stringify(body) }});
  btn.disabled = false;
  if (!r.ok) {{ showToast("Could not save featured positions — check your token.", "#b91c1c"); return; }}
  FRAM_ORDER.length = 0; ordered.forEach(p => FRAM_ORDER.push(p.url));
  const triggered = await triggerWorkflow();
  showToast(triggered ? "✓ Featured positions saved — dashboard refreshing (~2 min)" : "✓ Featured positions saved (refresh failed — try the Refresh button)", "#166534");
}}

// ── Column sort ──
let _sortCol = -1, _sortAsc = true;
function sortAdmin(col) {{
  if (_sortCol === col) {{ _sortAsc = !_sortAsc; }} else {{ _sortCol = col; _sortAsc = true; }}
  document.querySelectorAll("th[data-col]").forEach(th => {{
    th.classList.remove("asc", "desc");
    if (parseInt(th.dataset.col) === col) th.classList.add(_sortAsc ? "asc" : "desc");
  }});
  const tbody = document.getElementById("adminBody");
  Array.from(tbody.rows)
    .sort((a, b) => {{
      const ta = (a.cells[col]?.textContent || "").trim().toLowerCase();
      const tb = (b.cells[col]?.textContent || "").trim().toLowerCase();
      return _sortAsc ? ta.localeCompare(tb) : tb.localeCompare(ta);
    }})
    .forEach(r => tbody.appendChild(r));
}}

// ── Add Job by URL ──

async function addJobByUrl() {{
  const urlInput = document.getElementById("jobUrlInput");
  const statusEl = document.getElementById("addJobStatus");
  const btn      = document.getElementById("addJobBtn");
  const jobUrl   = urlInput.value.trim();

  if (!jobUrl) {{ statusEl.textContent = "Please enter a URL."; return; }}

  btn.disabled = true;
  statusEl.textContent = "Fetching job page…";

  let pageText = "";
  const proxies = [
    u => `https://api.allorigins.win/get?url=${{encodeURIComponent(u)}}`,
    u => `https://corsproxy.io/?${{encodeURIComponent(u)}}`,
  ];
  for (const makeUrl of proxies) {{
    try {{
      const proxyResp = await fetch(makeUrl(jobUrl), {{ signal: AbortSignal.timeout(8000) }});
      if (!proxyResp.ok) continue;
      const raw = await proxyResp.text();
      let html = raw;
      try {{ html = JSON.parse(raw).contents || raw; }} catch (_) {{}}
      pageText = html
        .replace(/<style[\s\S]*?<\/style>/gi, "")
        .replace(/<script[\s\S]*?<\/script>/gi, "")
        .replace(/<[^>]+>/g, " ")
        .replace(/\s+/g, " ")
        .trim()
        .slice(0, 12000);
      if (pageText.length > 200) break;
    }} catch (e) {{ console.warn("Proxy failed:", e.message); }}
  }}

  statusEl.textContent = "Parsing with Claude…";
  let job = {{}};
  try {{
    const prompt = pageText
      ? `Here is the text scraped from this job posting (${{jobUrl}}):\\n\\n${{pageText}}\\n\\nReturn ONLY a JSON object with: title, company, location (city + state/country), date_posted (YYYY-MM-DD or null), type (FULL_TIME/PART_TIME or null).`
      : `Job URL: ${{jobUrl}}\\nReturn ONLY a JSON object with: title, company, location, date_posted, type. Use null for fields you cannot determine.`;
    const resp = await fetch("https://api.anthropic.com/v1/messages", {{
      method: "POST",
      headers: {{
        "x-api-key": sessionStorage.getItem("anthropic_key") || "",
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
        "anthropic-dangerous-direct-browser-access": "true",
      }},
      body: JSON.stringify({{
        model: "claude-haiku-4-5-20251001",
        max_tokens: 256,
        messages: [{{ role: "user", content: prompt }}]
      }})
    }});
    if (!resp.ok) {{
      const errBody = await resp.json().catch(() => ({{}}));
      throw new Error(`Anthropic API error: ${{resp.status}} — ${{errBody.error?.message || JSON.stringify(errBody)}}`);
    }}
    const data = await resp.json();
    const text = data.content?.[0]?.text || "";
    const match = text.match(/\{{[\s\S]*\}}/);
    if (match) job = JSON.parse(match[0]);
  }} catch (err) {{
    statusEl.textContent = "Error parsing job: " + err.message;
    btn.disabled = false;
    return;
  }}

  if (!job.title) {{
    statusEl.textContent = "Could not extract job title. Try a different URL.";
    btn.disabled = false;
    return;
  }}

  document.getElementById("cfTitle").value    = job.title    || "";
  document.getElementById("cfCompany").value  = job.company  || "";
  document.getElementById("cfLocation").value = job.location || "";
  document.getElementById("cfDate").value     = job.date_posted || "";
  document.getElementById("jobConfirmForm").style.display = "block";
  statusEl.textContent = pageText.length > 200
    ? "Review the details below and fill in anything missing."
    : "Job board blocked scraping — please fill in the missing fields.";
  btn.disabled = false;
}}

async function confirmAddJob() {{
  const jobUrl      = document.getElementById("jobUrlInput").value.trim();
  const title       = document.getElementById("cfTitle").value.trim();
  const company     = document.getElementById("cfCompany").value.trim();
  const location    = document.getElementById("cfLocation").value.trim();
  const date_posted = document.getElementById("cfDate").value.trim();
  const statusEl    = document.getElementById("addJobStatus");

  if (!title) {{ statusEl.textContent = "Job title is required."; return; }}

  statusEl.textContent = "Saving to allocator_jobs.csv…";

  try {{
    const csvResp = await fetch(`https://api.github.com/repos/${{REPO}}/contents/allocator_jobs.csv`, {{ headers: ghHeaders() }});
    if (!csvResp.ok) throw new Error(`GitHub fetch error: ${{csvResp.status}}`);
    const csvData = await csvResp.json();
    const existing = atob(csvData.content.replace(/\\n/g, ""));
    function csvEsc(v) {{ return /[",\\n]/.test(v) ? `"${{v.replace(/"/g,'""')}}"` : v; }}
    const newRow = [csvEsc(title), csvEsc(company), csvEsc(location), date_posted, csvEsc(jobUrl), "", "Manual"].join(",") + "\\n";
    const putResp = await fetch(`https://api.github.com/repos/${{REPO}}/contents/allocator_jobs.csv`, {{
      method: "PUT",
      headers: ghHeaders(),
      body: JSON.stringify({{
        message: `Add manual job: ${{title}}`,
        content: btoa(unescape(encodeURIComponent(existing + newRow))),
        sha: csvData.sha,
        branch: "main"
      }})
    }});
    if (!putResp.ok) {{
      const errBody = await putResp.json().catch(() => ({{}}));
      throw new Error(errBody.message || `GitHub write error: ${{putResp.status}}`);
    }}
  }} catch (err) {{
    statusEl.textContent = "Error saving to CSV: " + err.message;
    return;
  }}

  const tbody = document.getElementById("adminBody");
  const tr = document.createElement("tr");
  const safeUrl = jobUrl.replace(/"/g, "&quot;");
  tr.innerHTML = `
    <td><a href="${{safeUrl}}" target="_blank" rel="noopener">${{title}}</a></td>
    <td>${{company}}</td>
    <td>${{location}}</td>
    <td>${{date_posted}}</td>
    <td></td>
    <td><span class="source-tag">Manual</span></td>
    <td><button class="hide-btn" data-url="${{safeUrl}}" onclick="hideJob(this)">Hide</button></td>
  `;
  tbody.insertBefore(tr, tbody.firstChild);

  document.getElementById("jobUrlInput").value = "";
  document.getElementById("jobConfirmForm").style.display = "none";
  statusEl.textContent = "";
  showToast("✓ Job added successfully!", "#166534");
}}

function cancelAddJob() {{
  document.getElementById("jobConfirmForm").style.display = "none";
  document.getElementById("addJobStatus").textContent = "";
  document.getElementById("addJobBtn").disabled = false;
}}

// ── Manual Refresh Jobs button ──
async function triggerRefresh() {{
  const btn    = document.getElementById("refreshBtn");
  const status = document.getElementById("refreshStatus");
  btn.disabled = true;
  btn.textContent = "Triggering…";
  status.textContent = "";
  const ok = await triggerWorkflow();
  if (ok) {{
    status.textContent = "✓ Refresh started — dashboard will update in ~2 minutes.";
    status.style.color = "#16a34a";
  }} else {{
    status.textContent = "Error triggering refresh — check your token.";
    status.style.color = "var(--burgundy)";
  }}
  btn.disabled = false;
  btn.textContent = "↻ Refresh Jobs";
}}
</script>
</body>
</html>
"""

    with open(ADMIN_PATH, "w", encoding="utf-8") as f:
        f.write(admin_html)
    print(f"Admin dashboard saved → {ADMIN_PATH}")


# ── Main ─────────────────────────────────────────────────────────────────────

def load_hidden_jobs() -> set:
    """Return a set of lowercased URLs that should be suppressed from the public dashboard."""
    p = pathlib.Path(HIDDEN_JOBS_PATH)
    if not p.exists():
        return set()
    return {line.strip().lower().rstrip("/") for line in p.read_text().splitlines() if line.strip() and not line.startswith("#")}


def _url_key(url: str) -> str:
    return url.lower().rstrip("/") if url else ""


def _dedup(jobs: list[dict]) -> list[dict]:
    """Remove duplicates. The job link is the identity. Only a job with no link falls back to
    title + company + location (so the same title in two cities is kept)."""
    seen = set()
    unique = []
    for j in jobs:
        key = _url_key(j["url"]) or (j["title"].lower().strip(), j["company"].lower().strip(),
                                     (j.get("location") or "").lower().strip())
        if key in seen:
            continue
        seen.add(key)
        unique.append(j)
    return unique


NON_APIFY_SOURCES = ("Manual", "NCPERS", "AllocatorJobs", "UTIMCO")


def _job_key(j: dict):
    return _url_key(j["url"]) or (j["title"].lower().strip(), j["company"].lower().strip())


def _previous_active_count() -> int:
    """Jobs on the public board as of the last saved CSV (rows not marked hidden)."""
    try:
        with open(CSV_PATH, newline="", encoding="utf-8") as f:
            return sum(1 for r in csv.DictReader(f) if r.get("status", "") not in ("hidden", "expired"))
    except OSError:
        return 0


SHRINK_LIMIT = 0.30   # stop if the board would lose more than this share of its jobs in one run


def main():
    print("=" * 60)
    print("  Institutional Allocator Job Scraper")
    print("=" * 60)

    # ── 1. Load historical jobs from CSV + fetch last 24 hours from Apify ──
    print("\n[Apify] Fetching last 24 hours …")
    recent_raw  = fetch_recent_items()
    recent_kept = filter_jobs(recent_raw) if recent_raw else []
    recent_jobs = [normalise(j) for j in recent_kept]
    write_run_report(recent_raw, recent_kept)
    print(f"  [Apify] {len(recent_jobs)} new/recent jobs after filtering.")

    # Backfill from any one-time datasets (cleared after use)
    if FALLBACK_DATASET_IDS:
        print("\n[Apify] Fetching backfill datasets …")
        backfill_raw  = fetch_one_time_datasets()
        backfill_jobs = [normalise(j) for j in filter_jobs(backfill_raw)] if backfill_raw else []
        print(f"  [Apify] {len(backfill_jobs)} backfill jobs after filtering.")
    else:
        backfill_jobs = []

    csv_jobs = load_csv_jobs()
    # When each manual / supplemental job was first seen (their rows are rebuilt every run, so keep the original date)
    n0 = len(csv_jobs)
    csv_jobs = [j for j in csv_jobs if j["source"] == "Manual" or not _company_excluded(j["company"])]
    if len(csv_jobs) < n0:
        print(f"  Removed {n0 - len(csv_jobs)} history job(s) from excluded companies (data/exclude_companies.txt).")
    first_seen = {_job_key(j): j["date_added"] for j in csv_jobs if j["source"] in NON_APIFY_SOURCES and j["date_added"]}
    # Drop jobs older than JOB_MAX_AGE_DAYS based on date_posted
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=JOB_MAX_AGE_DAYS)).date()
    before = len(csv_jobs)
    def _age_date(j: dict) -> str:
        return (j["date_posted"] or j["date_added"] or "")[:10]
    csv_jobs = [j for j in csv_jobs if _age_date(j) and datetime.strptime(_age_date(j), "%Y-%m-%d").date() >= cutoff]
    print(f"  Dropped {before - len(csv_jobs)} jobs older than {JOB_MAX_AGE_DAYS} days from CSV.")
    # Strip out old Manual/supplemental entries from CSV — they'll be re-fetched fresh
    csv_apify_jobs = [j for j in csv_jobs if j["source"] not in NON_APIFY_SOURCES]
    # History is re-checked against the current title rules, so a new exclusion also clears old rows
    def _title_still_ok(j: dict) -> bool:
        sc = scope_for(j["company"])
        return scope_title_ok(sc, j["title"]) if sc else passes_exclusions({"title": j["title"]})
    n_h = len(csv_apify_jobs)
    csv_apify_jobs = [j for j in csv_apify_jobs if _title_still_ok(j)]
    if len(csv_apify_jobs) < n_h:
        print(f"  Removed {n_h - len(csv_apify_jobs)} history job(s) whose title now matches data/title_exclude.txt.")

    # Merge: recent + backfill take precedence over CSV (placed first for dedup)
    apify_jobs = _dedup(recent_jobs + backfill_jobs + csv_apify_jobs)
    n_sc = len(apify_jobs)
    apify_jobs = apply_scope_caps(apify_jobs)
    if len(apify_jobs) < n_sc:
        print(f"  Scoped-firm cap (data/scoped_orgs.csv) removed {n_sc - len(apify_jobs)} job(s).")
    print(f"  [Apify] {len(apify_jobs)} total after merging with historical CSV.")

    # ── 2. Supplemental sources ───────────────────────────────────
    supp_raw  = scrape_all_supplemental()

    # Apply the same two-layer filter + exclusions to supplemental jobs
    # (they come in as already-normalised dicts, so we filter on the dict fields)
    def _supp_passes(j: dict) -> bool:
        # Manual sheet entries are pre-vetted — always include them
        if j.get("source") == "Manual":
            return True
        title = j["title"].lower()
        if not _INCLUDE_RE.search(title):
            return False
        if _EXCLUDE_RE.search(title):
            return False
        if not passes_geo_dict(j):
            return False
        return True

    supp_jobs = [j for j in supp_raw if _supp_passes(j)]
    print(f"\n  Supplemental raw: {len(supp_raw)}  →  after filter: {len(supp_jobs)}")

    # ── 3. Merge + dedup ──────────────────────────────────────────
    # Separate manual jobs so they are never dropped by dedup
    manual_jobs = [j for j in supp_jobs if j.get("source") == "Manual"]
    non_manual  = [j for j in supp_jobs if j.get("source") != "Manual"]

    deduped = _dedup(apify_jobs + non_manual)
    # Sort non-manual jobs by date descending (blank dates go last)
    deduped.sort(key=lambda j: j["date_posted"] or "0000", reverse=True)
    # Manual jobs always pinned to top
    all_jobs = manual_jobs + deduped

    # Drop any non-Manual job where the age date is older than JOB_MAX_AGE_DAYS
    before_cutoff = len(all_jobs)
    def _passes_cutoff(j: dict) -> bool:
        if j.get("source") == "Manual":
            return True
        age = (j.get("date_posted") or j.get("date_added") or "")[:10]
        if not age:
            return True
        try:
            return datetime.strptime(age, "%Y-%m-%d").date() >= cutoff
        except ValueError:
            return True
    all_jobs = [j for j in all_jobs if _passes_cutoff(j)]
    all_jobs = check_links(all_jobs)
    print(f"\n  Total unique jobs: {len(all_jobs)} ({before_cutoff - len(all_jobs)} dropped by age cutoff)")

    # ── 4. Apply hidden jobs filter for public dashboard ──────────
    # Hiding is a status, not a deletion: hidden jobs stay in the CSV and the admin page, and
    # come back to the public board when their URL is removed from hidden_jobs.txt.
    hidden = load_hidden_jobs()
    # Manual and supplemental jobs have no reliable posting date, so they expire JOB_MAX_AGE_DAYS after
    # they were first seen. Expired rows stay in the CSV (so the clock isn't reset while the source still
    # lists them) but are left off the public board and the admin page.
    today = datetime.now(timezone.utc).date()
    for j in all_jobs:
        if j["source"] in NON_APIFY_SOURCES:
            j["date_added"] = first_seen.get(_job_key(j), j["date_added"])
    def _expired(j):
        if j["source"] not in NON_APIFY_SOURCES:
            return False
        try:
            return (today - datetime.strptime(j["date_added"][:10], "%Y-%m-%d").date()).days > JOB_MAX_AGE_DAYS
        except ValueError:
            return False
    for j in all_jobs:
        j["status"] = "expired" if _expired(j) else ("hidden" if _url_key(j["url"]) in hidden else "active")
    n_exp = sum(j["status"] == "expired" for j in all_jobs)
    if n_exp:
        print(f"  {n_exp} manual/supplemental job(s) expired (first seen more than {JOB_MAX_AGE_DAYS} days ago).")
    n_hidden = sum(j["status"] == "hidden" for j in all_jobs)
    if n_hidden:
        print(f"  {n_hidden} job(s) marked hidden (kept in CSV and admin, not on the public dashboard).")

    # ── 5. Output ─────────────────────────────────────────────────
    all_jobs = [enrich(j) for j in all_jobs]
    public_jobs = [j for j in all_jobs if j["status"] == "active"]

    # Shrink guard: a run that would cut the board sharply is almost always a broken input, not real news.
    prev = _previous_active_count()
    if prev >= 100 and len(public_jobs) < prev * (1 - SHRINK_LIMIT) and not os.environ.get("ALLOW_SHRINK"):
        print(f"\nSTOPPED: the board would drop from {prev} to {len(public_jobs)} jobs "
              f"(more than {SHRINK_LIMIT:.0%}). Nothing was written. If this is intended, re-run with ALLOW_SHRINK=1.")
        sys.exit(1)

    save_csv(all_jobs)
    generate_html(public_jobs)           # public dashboard (no source, no delete)
    generate_overview_html(public_jobs)  # "Dashboard" page: platform summary
    generate_admin_html([j for j in all_jobs if j["status"] != "expired"])   # admin dashboard (source + hide buttons)

    # Summary by source
    from collections import Counter
    sources = Counter(j["source"] for j in public_jobs)
    print("\n  Jobs by source:")
    for src, n in sorted(sources.items(), key=lambda x: x[0] or ""):
        print(f"    {(src or 'Unknown'):30s} {n}")

    print("\nDone!")
    print(f"  CSV       : {CSV_PATH}")
    print(f"  Dashboard : {HTML_PATH}")
    print(f"  Admin     : {ADMIN_PATH}")
    print("=" * 60)

    if RUN_ERRORS:
        print("\nRUN FAILED — Apify problems this run:")
        for e in RUN_ERRORS:
            print(f"  - {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
