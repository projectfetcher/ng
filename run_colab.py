# ════════════════════════════════════════════════════════════════════════════
# STEP 1 — Install dependencies
# ════════════════════════════════════════════════════════════════════════════
import subprocess, sys

def application_contact(value):
    """Accept an explicit web application link or employer email."""
    from urllib.parse import unquote, urlsplit

    value = str(value or "").strip()
    if value.lower().startswith("mailto:"):
        value = unquote(value[7:].split("?", 1)[0]).strip()
    if re.fullmatch(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w.-]+\.[a-zA-Z]{2,}", value):
        return value
    try:
        url = urlsplit(value)
        if url.scheme in ("http", "https") and url.hostname and "." in url.hostname and not re.search(r"\s", value):
            return value
    except ValueError:
        pass
    return ""


def pip(*pkgs):
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *pkgs])
print("📦 Installing dependencies…")
pip(
    "pandas",
    "requests",
    "sentence-transformers",
    "language-tool-python==2.7.1",
    "nltk",
)
print("✅ Dependencies installed.\n")

# ════════════════════════════════════════════════════════════════════════════
# STEP 2 — Imports
# ════════════════════════════════════════════════════════════════════════════
import os, re, time, base64, hashlib, logging, warnings, io
from datetime import datetime
import pandas as pd
import requests
import nltk
from sentence_transformers import SentenceTransformer, util
import language_tool_python
warnings.filterwarnings("ignore")

for _resource, _name in [
    ("tokenizers/punkt_tab", "punkt_tab"),
    ("taggers/averaged_perceptron_tagger", "averaged_perceptron_tagger"),
]:
    try:
        nltk.data.find(_resource)
    except LookupError:
        nltk.download(_name, quiet=True)

# ── Logging ──────────────────────────────────────────────────────────────────
_root_logger = logging.getLogger()
_root_logger.setLevel(logging.DEBUG)
_root_logger.handlers.clear()
_fh = logging.FileHandler("debug.log")
_fh.setLevel(logging.DEBUG)
_fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
_root_logger.addHandler(_fh)
_ch = logging.StreamHandler()
_ch.setLevel(logging.INFO)
_ch.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
_root_logger.addHandler(_ch)
logger = logging.getLogger(__name__)

# ════════════════════════════════════════════════════════════════════════════
# STEP 3 — Secrets (GitHub Actions environment variables only)
# ════════════════════════════════════════════════════════════════════════════
def get_secret(name: str, fallback: str = "") -> str:
    """Read a secret from GitHub Actions environment variables."""
    val = os.environ.get(name, "").strip()
    if val:
        return val
    if fallback:
        return fallback
    raise EnvironmentError(
        f"\n❌ Secret '{name}' not found in environment variables.\n"
        f"   Fix: GitHub → Settings → Secrets and variables → Actions → New secret\n"
        f"   Then add '{name}' as a repository secret.\n"
    )

# ── Load all secrets ──────────────────────────────────────────────────────
MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY", "").strip()
MISTRAL_MODEL   = "mistral-small-latest"
MISTRAL_URL     = "https://api.mistral.ai/v1/chat/completions"
SHEET_ID        = os.environ.get("SHEET_ID", "").strip()
SHEET_GID       = "0"
_WP_BASE        = get_secret("WP_BASE_URL")
WP_BASE         = _WP_BASE.strip().rstrip("/")
if not WP_BASE.endswith("/wp-json/wp/v2"):
    WP_BASE += "/wp-json/wp/v2"
WP_URL          = f"{WP_BASE}/job-listings"
WP_COMPANY_URL  = f"{WP_BASE}/companies"
WP_MEDIA_URL    = f"{WP_BASE}/media"
WP_USERNAME     = get_secret("WP_USERNAME")
WP_APP_PASSWORD = get_secret("WP_APP_PASSWORD")

# Sent as the X-Internal-Auth header on every WordPress request so the
# Cloudflare Skip rule (header X-Internal-Auth == this value) lets it through.
INTERNAL_BOT_KEY = os.environ.get("INTERNAL_BOT_KEY", "").strip()
print("=" * 80)
if INTERNAL_BOT_KEY:
    print(f"[STARTUP CHECK] INTERNAL_BOT_KEY is SET (length={len(INTERNAL_BOT_KEY)}) "
          f"— X-Internal-Auth header WILL be sent on every WordPress request.")
else:
    print("[STARTUP CHECK] INTERNAL_BOT_KEY is EMPTY/MISSING — X-Internal-Auth header will NOT be sent.")
print("=" * 80)

# ── Country (set COUNTRY_NAME in the workflow; defaults to Nigeria) ─────────
COUNTRY_NAME = os.environ.get("COUNTRY_NAME", "").strip() or "Nigeria"
COUNTRY_SLUG = re.sub(r"[^a-z0-9]+", "_", COUNTRY_NAME.lower()).strip("_")

# ── Tracker CSV (same naming/format as processed_jobs_saudi_arabia.csv) ───
PROCESSED_IDS_FILE = f"processed_jobs_{COUNTRY_SLUG}.csv"
LEGACY_TRACKER_FILE = f"{COUNTRY_SLUG}_processed_job_ids.csv"   # old name, migrated automatically

JOB_TYPE_MAPPING = {
    "full-time": "full-time", "full time": "full-time", "fulltime": "full-time",
    "part-time": "part-time", "part time": "part-time", "parttime": "part-time",
    "contract": "contract", "contractor": "contract", "contracting": "contract",
    "temporary": "temporary", "temp": "temporary",
    "freelance": "freelance",
    "internship": "internship", "intern": "internship",
    "volunteer": "volunteer",
}
print(f"✅ Secrets loaded successfully. Country: {COUNTRY_NAME} | Tracker: {PROCESSED_IDS_FILE} | Bot key: {'set' if INTERNAL_BOT_KEY else 'NOT set'}\n")

# ════════════════════════════════════════════════════════════════════════════
# STEP 4 — Column definitions
# ════════════════════════════════════════════════════════════════════════════
APPSCRIPT_COLUMNS = [
    "Job Title", "Job Type", "Job Qualifications", "Job Experience",
    "Job Location", "Job Field", "Date Posted", "Deadline",
    "Job Description", "Application", "Company URL", "Company Name",
    "Company Logo", "Company Industry", "Company Founded", "Company Type",
    "Company Website", "Company Address", "Company Details", "Job URL",
    "Estimated Deadline", "Salary Range",
]

# ════════════════════════════════════════════════════════════════════════════
# STEP 5 — Google Sheet reader
# ════════════════════════════════════════════════════════════════════════════
def fetch_sheet_as_df(sheet_id: str, gid: str = "0") -> pd.DataFrame:
    url = (
        f"https://docs.google.com/spreadsheets/d/{sheet_id}"
        f"/export?format=csv&gid={gid}"
    )
    print(f"📥 Fetching Google Sheet…")
    resp = requests.get(url, timeout=30)
    if resp.status_code == 403:
        raise PermissionError(
            "\n❌ Google Sheet is not public.\n"
            "Fix: Sheet → Share → General access → 'Anyone with the link' → Viewer\n"
        )
    resp.raise_for_status()
    resp.encoding = "utf-8"
    df = pd.read_csv(io.StringIO(resp.text), encoding="utf-8", encoding_errors="replace")
    df = df.dropna(how="all").reset_index(drop=True)
    print(f"✅ Loaded {len(df)} rows, {len(df.columns)} columns.\n")
    return df

def map_columns(df: pd.DataFrame) -> pd.DataFrame:
    col_lookup = {c.lower().strip(): c for c in df.columns}
    ALIASES = {
        "Job Title":          ["title", "position", "role", "vacancy", "job name"],
        "Job Type":           ["type", "employment type", "contract type", "work type"],
        "Job Qualifications": ["qualifications", "qualification", "education", "degree"],
        "Job Experience":     ["experience", "exp", "years experience", "work experience"],
        "Job Location":       ["location", "city", "town", "region", "county", "place"],
        "Job Field":          ["field", "sector", "category", "job category"],
        "Date Posted":        ["posted", "post date", "published", "created"],
        "Deadline":           ["closing date", "expiry", "apply by", "close date", "end date"],
        "Job Description":    ["description", "details", "duties", "responsibilities",
                               "summary", "content", "job details"],
        "Application":        ["apply", "apply url", "apply link", "application url",
                               "application link", "apply email", "application email",
                               "email", "contact email", "how to apply"],
        "Company URL":        ["company url", "company link", "employer url"],
        "Company Name":       ["company", "employer", "organisation", "organization", "firm"],
        "Company Logo":       ["logo", "logo url", "company image", "company logo url"],
        "Company Industry":   ["industry", "company sector", "business type"],
        "Company Founded":    ["founded", "year founded", "established"],
        "Company Type":       ["company type", "org type"],
        "Company Website":    ["website", "company web", "web", "site", "company site"],
        "Company Address":    ["address", "location address"],
        "Company Details":    ["company description", "about company", "company bio",
                               "company profile", "about", "company info"],
        "Job URL":            ["url", "source url", "source", "link", "job link",
                               "original url", "reference url"],
        "Estimated Deadline": ["estimated expiry", "calculated deadline", "auto deadline"],
        "Salary Range":       ["salary", "salary range", "pay", "remuneration",
                               "compensation", "pay range", "wage", "wages"],
    }
    for internal, aliases in ALIASES.items():
        if internal in df.columns:
            continue
        for alias in aliases:
            if alias in col_lookup:
                df = df.rename(columns={col_lookup[alias]: internal})
                col_lookup = {c.lower().strip(): c for c in df.columns}
                break
    for col in APPSCRIPT_COLUMNS:
        if col not in df.columns:
            df[col] = ""
    return df

def print_column_mapping(df: pd.DataFrame):
    print("┌─ COLUMN MAPPING " + "─"*42 + "┐")
    for col in APPSCRIPT_COLUMNS:
        has_data = (
            col in df.columns
            and df[col].notna().any()
            and (df[col].astype(str).str.strip() != "").any()
        )
        if has_data:
            sample = str(df[col].replace("", pd.NA).dropna().iloc[0])[:50]
            print(f"│ ✅ {col:<25} → {sample!r}")
        else:
            print(f"│ ⚠️  {col:<25} → NOT FOUND / empty")
    print("└" + "─"*59 + "┘\n")

# ════════════════════════════════════════════════════════════════════════════
# STEP 6 — Utilities
# ════════════════════════════════════════════════════════════════════════════
grammar_tool = language_tool_python.LanguageTool(
    "en-US", remote_server="https://api.languagetool.org"
)
similarity_model = SentenceTransformer("all-MiniLM-L6-v2", device="cpu")

_MOJIBAKE = [
    ("Â", ""), ("â€™", "'"), ("â€œ", '"'), ("â€\x9d", '"'), ("â€", '"'),
    ("â€¢", "•"), ("â„¢", "™"), ("\u00a0", " "), ("\u200b", ""), ("\ufeff", ""),
]

def _fix_mojibake(text: str) -> str:
    for pattern, replacement in _MOJIBAKE:
        text = text.replace(pattern, replacement)
    text = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]", "", text)
    return text

def sanitize_text(text, is_url=False, is_email=False) -> str:
    if not isinstance(text, str):
        text = str(text) if pd.notna(text) else ""
    text = text.strip()
    if text in ("nan", "None", "NaN", "", "N/A", "n/a", "NA", "na"):
        return ""
    text = _fix_mojibake(text)
    if is_url or is_email:
        return re.sub(r"[ \t\r\n\f\v]+", " ", text).strip()
    text = re.sub(r"#+\s*", "", text)
    text = re.sub(r"\*\*", "", text)
    text = re.sub(r"[^\x20-\x7E\n\u00C0-\u017F\u2013\u2014\u2018-\u201D\u2022]", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()

def grammar_correct(text: str) -> str:
    try:
        return language_tool_python.utils.correct(text, grammar_tool.check(text))
    except Exception:
        return text

def similarity_score(a: str, b: str) -> float:
    try:
        emb = similarity_model.encode([a, b], convert_to_tensor=True)
        return float(util.pytorch_cos_sim(emb[0], emb[1]))
    except Exception:
        return 0.0

def clean_output(text: str) -> str:
    text = _fix_mojibake(text)
    # strip LanguageTool rate-limit artifacts
    text = re.sub(r"\(suggestion limit reached\)", "", text, flags=re.I)
    for pat in [r"\[/?INST\]", r"</?s>",
                r"(?i)(rewritten?|rephrased?|output|paraphrase[d]?)[:\s]+",
                r"\*\*", r"###", r"---"]:
        text = re.sub(pat, "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return grammar_correct(text.strip())

def normalise_job_type(raw: str) -> str:
    return JOB_TYPE_MAPPING.get(raw.lower().strip(), "full-time")

def make_job_id(row: pd.Series, idx: int) -> str:
    src = sanitize_text(str(row.get("Job URL", "")), is_url=True)
    if src:
        return hashlib.md5(src.encode()).hexdigest()[:16]
    seed = f"{row.get('Job Title','')}{row.get('Company Name','')}{idx}"
    return hashlib.md5(seed.encode()).hexdigest()[:16]

# ════════════════════════════════════════════════════════════════════════════
# STEP 7 — Duplicate tracker  (same format as processed_jobs_saudi_arabia.csv)
# ════════════════════════════════════════════════════════════════════════════
TRACKER_COLUMNS = [
    "Job ID", "Job URL", "Job Title", "Company Name",
    "Status", "Timestamp", "WP ID",
    "Short Description", "Location", "Job Type", "Job Site URL",
    "Sheet Row",
]

def _normalise_legacy_status(df: pd.DataFrame) -> pd.DataFrame:
    """Old rows stored 'posted|wp_id=123|https://…' in Status. Split them into proper columns."""
    for i, s in df["Status"].items():
        if str(s).startswith("posted|"):
            wp_id, url = "", ""
            for part in str(s).split("|")[1:]:
                if part.startswith("wp_id="):
                    wp_id = part[len("wp_id="):]
                elif part.startswith("http"):
                    url = part
            df.at[i, "Status"] = "posted"
            if not df.at[i, "WP ID"]:
                df.at[i, "WP ID"] = wp_id
            if not df.at[i, "Job Site URL"]:
                df.at[i, "Job Site URL"] = url
    return df

def _read_tracker(path: str = None) -> pd.DataFrame:
    """Read tracker as strings so mixed/new columns never cause dtype errors."""
    df = pd.read_csv(path or PROCESSED_IDS_FILE, dtype=str, keep_default_na=False)
    for col in TRACKER_COLUMNS:
        if col not in df.columns:
            df[col] = ""
    df = _normalise_legacy_status(df)
    return df[TRACKER_COLUMNS + [c for c in df.columns if c not in TRACKER_COLUMNS]]

def _init_tracker():
    """Create the tracker, migrate the legacy file, or upgrade an older tracker in place."""
    if os.path.exists(PROCESSED_IDS_FILE):
        _read_tracker().to_csv(PROCESSED_IDS_FILE, index=False)
    elif os.path.exists(LEGACY_TRACKER_FILE):
        logger.info(f"Migrating legacy tracker {LEGACY_TRACKER_FILE} → {PROCESSED_IDS_FILE}")
        _read_tracker(LEGACY_TRACKER_FILE).to_csv(PROCESSED_IDS_FILE, index=False)
    else:
        pd.DataFrame(columns=TRACKER_COLUMNS).to_csv(PROCESSED_IDS_FILE, index=False)

def load_processed_ids() -> tuple:
    _init_tracker()
    df = _read_tracker()
    df = df[df["Status"].fillna("").str.split("|", n=1).str[0] == "posted"]
    return (
        set(df["Job ID"].astype(str)),
        set(df["Job URL"].astype(str)),
    )

def _upsert_row(job_id: str, updates: dict):
    _init_tracker()
    df   = _read_tracker()
    mask = df["Job ID"].astype(str) == str(job_id)
    if mask.any():
        for col, val in updates.items():
            if col in df.columns:
                df.loc[mask, col] = "" if val is None else str(val)
        df.loc[mask, "Timestamp"] = datetime.now().isoformat()
    else:
        row = {c: "" for c in df.columns}
        row["Job ID"] = job_id
        row["Timestamp"] = datetime.now().isoformat()
        row.update({k: ("" if v is None else str(v)) for k, v in updates.items() if k in row})
        df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
    df.to_csv(PROCESSED_IDS_FILE, index=False)

SHORT_DESC_LEN = 220

def make_short_description(text: str, limit: int = SHORT_DESC_LEN) -> str:
    """~220-char plain-text summary, cut on a word boundary."""
    text = sanitize_text(text or "")
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[\u2022\*\-]{1,2}\s+", "", text)      # bullets
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-") + "\u2026"

def _pretty_job_type(raw: str) -> str:
    t = JOB_TYPE_MAPPING.get((raw or "").lower().strip(), (raw or "").strip().lower())
    return t.replace("-", " ").title() if t else ""

def mark_read(job_id, job_url, title, company, sheet_row):
    _upsert_row(job_id, {"Job URL": job_url, "Job Title": title,
                          "Company Name": company, "Status": "read",
                          "Sheet Row": sheet_row})

def mark_paraphrased(job_id):
    _upsert_row(job_id, {"Status": "paraphrased"})

def mark_posted(job_id, wp_id, wp_url, info: dict | None = None):
    # Always store a usable WordPress URL (fallback to ?p=ID)
    if not wp_url and wp_id and WP_BASE:
        wp_url = f"{WP_BASE.replace('/wp-json/wp/v2', '')}/?p={wp_id}"
    updates = {
        "Status": "posted",
        "WP ID": wp_id,
        "Job Site URL": wp_url or "",
    }
    if info:
        updates.update({
            "Short Description": make_short_description(info.get("description", "")),
            "Location":          sanitize_text(info.get("location", "")),
            "Job Type":          _pretty_job_type(info.get("job_type", "")),
        })
    _upsert_row(job_id, updates)

def mark_failed(job_id, reason):
    _upsert_row(job_id, {"Status": f"failed|{reason}"})

def print_tracker_summary():
    if not os.path.exists(PROCESSED_IDS_FILE):
        return
    df = _read_tracker()
    print(f"\n{'═'*55}")
    print(f" TRACKER SUMMARY ({len(df)} total records)")
    print(f"{'═'*55}")
    counts = df["Status"].str.split("|").str[0].value_counts()
    icons = {"read": "🔵", "paraphrased": "🟡", "posted": "✅", "failed": "❌"}
    for status, count in counts.items():
        print(f" {icons.get(status,'⚪')} {status:<15} {count}")
    print(f"{'═'*55}\n")

# ── Immediate tracker sync to the repo (GitHub Actions only) ────────────────
# Without this the CSV only reaches the repo after the whole run finishes.
# With it, the CSV is committed + pushed right after every posted job.
# ── Posted-jobs CSV for the Gmail add-on (same 22 columns as the Google Sheet) ──
JOBS_CSV_FILE = "posted_jobs.csv"
JOBS_CSV_MAX_ROWS = 500          # newest first; older rows drop off
_URL_COLS = ("Application", "Company URL", "Company Logo", "Company Website", "Job URL")

def append_job_csv(row, title, description, wp_url=""):
    """Add one successfully posted job to the jobs CSV. Never raises."""
    try:
        rec = {c: sanitize_text(str(row.get(c, ""))) for c in APPSCRIPT_COLUMNS}
        for c in _URL_COLS:
            rec[c] = sanitize_text(str(row.get(c, "")), is_url=True)
        rec["Job Title"] = title
        rec["Job Description"] = description
        if not rec["Date Posted"]:
            rec["Date Posted"] = datetime.now().strftime("%Y-%m-%d")
        new = pd.DataFrame([rec], columns=APPSCRIPT_COLUMNS)
        if os.path.exists(JOBS_CSV_FILE):
            old = pd.read_csv(JOBS_CSV_FILE, dtype=str, keep_default_na=False)
            for c in APPSCRIPT_COLUMNS:
                if c not in old.columns:
                    old[c] = ""
            df = pd.concat([new, old[APPSCRIPT_COLUMNS]], ignore_index=True)
        else:
            df = new
        key = df["Job URL"].where(df["Job URL"] != "", df["Job Title"] + "|" + df["Company Name"])
        df = df[~key.duplicated(keep="first")].head(JOBS_CSV_MAX_ROWS)
        df.to_csv(JOBS_CSV_FILE, index=False, encoding="utf-8")
    except Exception as e:
        logger.warning(f"jobs CSV update failed: {e}")

GIT_PUSH_TRACKER = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"

def _git(*args, timeout: int = 60):
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=timeout)

def push_tracker_now(message: str):
    """Commit and push the tracker CSV immediately. Never raises."""
    if not GIT_PUSH_TRACKER:
        return
    try:
        _git("config", "user.name",  "github-actions[bot]")
        _git("config", "user.email", "github-actions[bot]@users.noreply.github.com")
        _git("add", PROCESSED_IDS_FILE)
        if os.path.exists(JOBS_CSV_FILE):
            _git("add", JOBS_CSV_FILE)
        if _git("diff", "--cached", "--quiet").returncode == 0:
            return  # nothing changed
        _git("commit", "-m", f"{message} [skip ci]")
        for attempt in range(4):
            # Rebase first so pushes from other workflows don't reject ours
            _git("pull", "--rebase", "--autostash")
            push = _git("push")
            if push.returncode == 0:
                logger.info(f"📌 Tracker pushed: {message}")
                return
            logger.warning(f"Tracker push attempt {attempt+1} failed: {push.stderr.strip()[:200]}")
            time.sleep(2 + attempt * 2)
    except Exception as e:
        logger.warning(f"push_tracker_now error: {e}")

# ════════════════════════════════════════════════════════════════════════════
# STEP 8 — Mistral API
# ════════════════════════════════════════════════════════════════════════════
def mistral_generate(prompt: str, max_tokens: int = 400, temperature: float = 0.7) -> str:
    if getattr(mistral_generate, "unavailable", False):
        return ""
    try:
        response = requests.post(
            MISTRAL_URL,
            headers={
                "Authorization": f"Bearer {MISTRAL_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": MISTRAL_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
            timeout=30,
        )
        if response.status_code in (401, 402, 403, 429):
            mistral_generate.unavailable = True
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        logger.error(f"Mistral API error: {e}")
        return ""

def paraphrase_title(title: str) -> str:
    clean = sanitize_text(title)
    if not clean:
        return title

    print(f"\n ┌─ TITLE PARAPHRASE {'─'*45}")
    print(f" │ Original : \"{clean}\"")
    print(f" │ {'─'*60}")

    best_result = None
    best_sim = 0.0

    for attempt in range(4):
        temp = round(0.68 + attempt * 0.06, 2)
        print(f" │ Attempt {attempt+1} (temp={temp}):")

        prompt = (
            f"Rewrite this job title professionally using different words. "
            f"Output ONLY the rewritten title, nothing else. "
            f"Keep it between 4 and 12 words.\n\nJob title: {clean}"
        )

        raw = mistral_generate(prompt, max_tokens=50, temperature=temp)
        result = clean_output(raw).split("\n")[0].strip().strip('"').strip("'")

        wc = len(result.split()) if result else 0
        sim = similarity_score(clean, result) if result else 0.0
        is_dup = result.lower().strip() == clean.lower().strip()

        print(f" │    Output  : \"{result}\"")
        print(f" │    Words   : {wc} | Similarity: {sim:.3f} | Duplicate: {'Yes ⚠️' if is_dup else 'No'}")

        valid = bool(result) and 4 <= wc <= 14 and sim >= 0.55 and not is_dup

        if not valid:
            reasons = []
            if not result:           reasons.append("empty output")
            if wc < 4:               reasons.append(f"too short ({wc} words, min=4)")
            if wc > 14:              reasons.append(f"too long ({wc} words, max=14)")
            if sim < 0.55:           reasons.append(f"sim={sim:.3f} < 0.55")
            if is_dup:               reasons.append("identical to original")
            print(f" │    → ❌ REJECTED — {', '.join(reasons)}")
        else:
            if sim > best_sim:
                best_sim = sim
                best_result = result
                print(f" │    → ✅ ACCEPTED — new best candidate (sim={sim:.3f})")
            else:
                print(f" │    → ✅ VALID but not better than current best (best sim={best_sim:.3f})")

        print(f" │ {'─'*60}")
        time.sleep(1)

    if best_result:
        print(f" │ 🏆 FINAL SELECTED : \"{best_result}\"")
        print(f" │    Similarity     : {best_sim:.3f}")
        print(f" └{'─'*65}")
        return best_result
    else:
        print(f" │ ⚠️  No valid paraphrase found → Keeping original: \"{clean}\"")
        print(f" └{'─'*65}")
        return clean


def paraphrase_description(text: str) -> str:
    clean = sanitize_text(text)
    if not clean:
        return text

    paragraphs = [p.strip() for p in clean.split("\n") if p.strip()]
    rewritten = []
    success_count = 0

    print(f"\n ┌─ DESCRIPTION PARAPHRASE ({len(paragraphs)} paragraphs) {'─'*25}")

    for i, para in enumerate(paragraphs):
        orig_wc = len(para.split())

        print(f"\n │ ┌─ Paragraph {i+1}/{len(paragraphs)} {'─'*50}")
        print(f" │ │ ORIGINAL ({orig_wc} words):")
        # Word-wrap original at ~100 chars
        orig_words = para.split()
        orig_line = []
        for w in orig_words:
            orig_line.append(w)
            if len(" ".join(orig_line)) >= 100:
                print(f" │ │    {' '.join(orig_line)}")
                orig_line = []
        if orig_line:
            print(f" │ │    {' '.join(orig_line)}")
        print(f" │ │ {'─'*60}")

        prompt = (
            f"Rewrite this job description paragraph professionally. "
            f"Keep ALL facts, requirements, and responsibilities. "
            f"Use different sentence structure and vocabulary. "
            f"Output ONLY the rewritten paragraph — no labels, no explanation.\n\n"
            f"Original:\n{para}"
        )

        best_result = None
        best_sim = 0.0
        accepted_text = None
        attempts_log = []

        for attempt in range(3):
            temp = round(0.65 + attempt * 0.08, 2)
            print(f" │ │ Attempt {attempt+1}/3 (temp={temp}):")

            raw = mistral_generate(prompt, max_tokens=500, temperature=temp)
            result = clean_output(raw).strip()

            rw = len(result.split()) if result else 0
            sim = similarity_score(para, result) if result and rw >= 5 else 0.0

            # Print paraphrased output word-wrapped
            if result:
                print(f" │ │    Paraphrased ({rw} words, sim={sim:.3f}):")
                words = result.split()
                line = []
                for w in words:
                    line.append(w)
                    if len(" ".join(line)) >= 100:
                        print(f" │ │       {' '.join(line)}")
                        line = []
                if line:
                    print(f" │ │       {' '.join(line)}")
            else:
                print(f" │ │    Paraphrased : (no output from model)")

            attempts_log.append((attempt + 1, temp, result, rw, sim))

            valid = bool(result) and rw >= 8 and sim >= 0.48

            if not valid:
                reasons = []
                if not result:      reasons.append("empty output")
                if rw < 8:          reasons.append(f"too short ({rw} words, min=8)")
                if sim < 0.48:      reasons.append(f"sim={sim:.3f} < 0.48")
                print(f" │ │    → ❌ REJECTED — {', '.join(reasons)}")
                if result and sim > best_sim:
                    best_sim = sim
                    best_result = result
                    print(f" │ │       (stored as best fallback, sim={sim:.3f})")
            else:
                print(f" │ │    → ✅ ACCEPTED on attempt {attempt+1}")
                rewritten.append(result)
                success_count += 1
                accepted_text = result
                break

            print(f" │ │ {'─'*60}")
            time.sleep(1)

        # Fallback logic
        if accepted_text is None:
            print(f" │ │ {'─'*60}")
            if best_result and best_sim >= 0.40:
                print(f" │ │ 🔁 FALLBACK — Using best attempt (sim={best_sim:.3f}):")
                words = best_result.split()
                line = []
                for w in words:
                    line.append(w)
                    if len(" ".join(line)) >= 100:
                        print(f" │ │    {' '.join(line)}")
                        line = []
                if line:
                    print(f" │ │    {' '.join(line)}")
                rewritten.append(best_result)
                success_count += 1
            else:
                print(f" │ │ ⚠️  KEPT ORIGINAL — no acceptable paraphrase found")
                print(f" │ │    (best sim achieved: {best_sim:.3f}, threshold=0.40)")
                rewritten.append(para)

        print(f" │ └{'─'*62}")

    print(f"\n │ SUMMARY: {success_count}/{len(paragraphs)} paragraphs successfully paraphrased")
    print(f" └{'─'*80}\n")

    return "\n\n".join(rewritten)


def paraphrase_company(text: str) -> str:
    clean = sanitize_text(text)
    if not clean:
        return text

    print(f"\n ┌─ COMPANY PARAPHRASE {'─'*43}")
    orig_wc = len(clean.split())
    print(f" │ Original ({orig_wc} words):")
    orig_words = clean.split()
    line = []
    for w in orig_words:
        line.append(w)
        if len(" ".join(line)) >= 100:
            print(f" │    {' '.join(line)}")
            line = []
    if line:
        print(f" │    {' '.join(line)}")
    print(f" │ {'─'*60}")

    prompt = (
        f"Rewrite this company description professionally. "
        f"Preserve all facts. Use different wording. "
        f"Output ONLY the rewritten description.\n\nOriginal:\n{clean}"
    )

    raw = mistral_generate(prompt, max_tokens=600, temperature=0.68)
    result = clean_output(raw)
    rw = len(result.split()) if result else 0
    sim = similarity_score(clean, result) if result and rw >= 10 else 0.0

    if result and rw >= 10:
        print(f" │ Paraphrased ({rw} words, sim={sim:.3f}):")
        words = result.split()
        line = []
        for w in words:
            line.append(w)
            if len(" ".join(line)) >= 100:
                print(f" │    {' '.join(line)}")
                line = []
        if line:
            print(f" │    {' '.join(line)}")
        print(f" │ → ✅ ACCEPTED")
        print(f" └{'─'*65}")
        time.sleep(1)
        return result
    else:
        reasons = []
        if not result:   reasons.append("empty output")
        if rw < 10:      reasons.append(f"too short ({rw} words, min=10)")
        print(f" │ → ❌ REJECTED — {', '.join(reasons)} — keeping original")
        print(f" └{'─'*65}")
        time.sleep(1)
        return clean


def paraphrase_tagline(text: str) -> str:
    clean = sanitize_text(text[:300])
    if not clean:
        return text

    print(f"\n ┌─ TAGLINE PARAPHRASE {'─'*43}")
    print(f" │ Original : \"{clean}\"")
    print(f" │ {'─'*60}")

    prompt = (
        f"Rewrite this company tagline as a crisp, professional phrase. "
        f"Output ONLY the rewritten tagline (5–12 words). No explanation.\n\n"
        f"Original: {clean}"
    )

    raw = mistral_generate(prompt, max_tokens=35, temperature=0.75)
    result = clean_output(raw).split("\n")[0].strip().strip('"').strip("'")
    wc = len(result.split()) if result else 0
    sim = similarity_score(clean, result) if result else 0.0

    print(f" │ Paraphrased : \"{result}\"")
    print(f" │ Words: {wc} | Similarity: {sim:.3f}")

    if result and 3 <= wc <= 15:
        print(f" │ → ✅ ACCEPTED")
        print(f" └{'─'*65}")
        time.sleep(1)
        return result
    else:
        reasons = []
        if not result:   reasons.append("empty output")
        if wc < 3:       reasons.append(f"too short ({wc} words, min=3)")
        if wc > 15:      reasons.append(f"too long ({wc} words, max=15)")
        print(f" │ → ❌ REJECTED — {', '.join(reasons)} — keeping original")
        print(f" └{'─'*65}")
        time.sleep(1)
        return clean

# ════════════════════════════════════════════════════════════════════════════
# STEP 10 — WordPress helpers
# ════════════════════════════════════════════════════════════════════════════
def wp_headers():
    token = base64.b64encode(f"{WP_USERNAME}:{WP_APP_PASSWORD}".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
    # Cloudflare WAF bypass header for every WordPress request (X-Internal-Auth)
    if INTERNAL_BOT_KEY:
        headers["X-Internal-Auth"] = INTERNAL_BOT_KEY
    return headers

def upload_logo(logo_url: str):
    logo_url = sanitize_text(logo_url, is_url=True)
    if not logo_url or not logo_url.startswith("http"):
        return None
    ext = logo_url.lower().rsplit(".", 1)[-1]
    if ext not in ("png", "jpg", "jpeg", "webp"):
        return None
    try:
        img = requests.get(logo_url, timeout=10)
        img.raise_for_status()
        h = wp_headers()
        h["Content-Disposition"] = f"attachment; filename={logo_url.split('/')[-1]}"
        h["Content-Type"] = img.headers.get("content-type", "image/jpeg")
        r = requests.post(WP_MEDIA_URL, headers=h, data=img.content,
                          auth=(WP_USERNAME, WP_APP_PASSWORD), timeout=15, verify=False)
        r.raise_for_status()
        return r.json().get("id")
    except Exception as e:
        logger.error(f"Logo upload error: {e}")
        return None

def get_or_create_term(taxonomy_url: str, name: str):
    if not name or not name.strip():
        return None
    slug = re.sub(r"[^a-z0-9-]", "-", name.lower().strip())
    try:
        r = requests.get(f"{taxonomy_url}?slug={slug}",
                         headers=wp_headers(), timeout=10, verify=False)
        terms = r.json()
        if isinstance(terms, list) and terms:
            return terms[0]["id"]
    except Exception:
        pass
    try:
        r = requests.post(taxonomy_url,
                          json={"name": name, "slug": slug},
                          headers=wp_headers(),
                          auth=(WP_USERNAME, WP_APP_PASSWORD),
                          timeout=10, verify=False)
        return r.json().get("id")
    except Exception as e:
        logger.error(f"Term create error '{name}': {e}")
        return None

def save_company(company_data: dict):
    name = sanitize_text(company_data.get("company_name", ""))
    if not name or name in ("Unknown Company", "nan"):
        return None, None
    slug = re.sub(r"[^a-z0-9-]", "-", name.lower())
    try:
        r = requests.get(f"{WP_COMPANY_URL}?slug={slug}",
                         headers=wp_headers(), timeout=10, verify=False)
        posts = r.json()
        if isinstance(posts, list) and posts:
            logger.info(f"⏭ Company exists: {name}")
            return posts[0]["id"], posts[0].get("link")
    except Exception:
        pass
    attachment_id = upload_logo(company_data.get("company_logo", ""))
    raw = company_data.get("company_details", "")
    details = paraphrase_company(raw) if raw else ""
    tagline = paraphrase_tagline(raw[:300]) if raw else ""
    payload = {
        "title": name,
        "content": details,
        "status": "publish",
        "featured_media": attachment_id or 0,
        "meta": {
            "_company_name": name,
            "_company_logo": str(attachment_id) if attachment_id else "",
            "_company_industry": sanitize_text(company_data.get("company_industry", "")),
            "_company_website": sanitize_text(company_data.get("company_website", ""), is_url=True),
            "_company_tagline": tagline,
        },
    }
    try:
        r = requests.post(WP_COMPANY_URL, json=payload, headers=wp_headers(),
                          auth=(WP_USERNAME, WP_APP_PASSWORD), timeout=15, verify=False)
        r.raise_for_status()
        post = r.json()
        logger.info(f"✅ Company posted: {name} → ID {post.get('id')}")
        return post.get("id"), post.get("link")
    except Exception as e:
        logger.error(f"Company post error '{name}': {e}")
        return None, None

def save_job(row: pd.Series, title: str, description: str) -> tuple:
    h = wp_headers()
    for jt_label in ["Full Time", "Part Time", "Contract",
                     "Temporary", "Freelance", "Internship", "Volunteer"]:
        get_or_create_term(f"{WP_BASE}/job_listing_type", jt_label)
    location    = sanitize_text(str(row.get("Job Location", COUNTRY_NAME)))
    raw_type    = sanitize_text(str(row.get("Job Type", "Full-time")))
    job_type_s  = normalise_job_type(raw_type) if raw_type else ""
    company     = sanitize_text(str(row.get("Company Name", "")))
    application = application_contact(row.get("Application", ""))
    deadline    = sanitize_text(str(row.get("Deadline", "")))
    logo_url    = sanitize_text(str(row.get("Company Logo", "")), is_url=True)
    co_website  = sanitize_text(str(row.get("Company Website", "")), is_url=True)
    qualif      = sanitize_text(str(row.get("Job Qualifications", "")))
    experience  = sanitize_text(str(row.get("Job Experience", "")))
    industry    = sanitize_text(str(row.get("Company Industry", "")))
    co_address  = sanitize_text(str(row.get("Company Address", "")))
    job_field   = sanitize_text(str(row.get("Job Field", "")))
    job_url     = sanitize_text(str(row.get("Job URL", "")), is_url=True)
    co_founded  = sanitize_text(str(row.get("Company Founded", "")))
    co_type     = sanitize_text(str(row.get("Company Type", "")))
    salary      = sanitize_text(str(row.get("Salary Range", "")))
    if not deadline:
        deadline = sanitize_text(str(row.get("Estimated Deadline", "")))
    is_email = bool(re.match(
        r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$", application))
    is_url_v = bool(re.match(r"^https?://[^\s]+$", application))
    if not application:
        return None, None, False
    # Different employers often advertise the same title. Match the source instead.
    source = job_url or "|".join((company, location, title, application, deadline))
    key = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
    legacy = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:80]
    slug = f"{legacy or 'job'}-{key}"
    try:
        r = requests.get(WP_URL, params={"slug": ",".join(filter(None, (slug, legacy)))},
                         headers=h, auth=(WP_USERNAME, WP_APP_PASSWORD), timeout=15)
        r.raise_for_status()
        posts = r.json()
        if not isinstance(posts, list):
            raise ValueError("Invalid WordPress listing response")
        for post in posts:
            if post.get("status") != "publish" or not post.get("id"):
                continue
            meta = post.get("meta") or {}
            old_url = meta.get("_job_source_url") if isinstance(meta, dict) else None
            if post.get("slug") == slug or (job_url and old_url == job_url):
                return post["id"], post.get("link"), False
    except (requests.RequestException, ValueError) as error:
        logger.error("Could not verify duplicate status: %s", error)
        return None, None, False
    attachment_id   = upload_logo(logo_url)
    region_term_id  = get_or_create_term(f"{WP_BASE}/job_listing_region", location)
    job_type_term_id = get_or_create_term(f"{WP_BASE}/job_listing_type",
                                           job_type_s.replace("-", " ").title()) if job_type_s else None
    payload = {
        "slug": slug,
        "title": title,
        "content": description,
        "status": "publish",
        "featured_media": attachment_id or 0,
        "meta": {
            "_job_title":         title,
            "_job_location":      location,
            "_job_type":          job_type_s,
            "_job_description":   description,
            "_application":       application,
            "_job_expires":       deadline,
            "_company_name":      company,
            "_company_website":   co_website,
            "_company_logo":      str(attachment_id) if attachment_id else "",
            "_company_industry":  industry,
            "_company_address":   co_address,
            "_company_founded":   co_founded,
            "_company_type":      co_type,
            "_job_qualifications": qualif,
            "_job_experiences":   experience,
            "_job_field":         job_field,
            "_job_source_url":    job_url,
            "_job_salary":        salary,
        },
    }
    if region_term_id:
        payload["job_listing_region"] = [region_term_id]
    if job_type_term_id:
        payload["job_listing_type"] = [job_type_term_id]
    for attempt in range(3):
        try:
            r = requests.post(WP_URL, json=payload, headers=h,
                              auth=(WP_USERNAME, WP_APP_PASSWORD),
                              timeout=20, verify=False)
            r.raise_for_status()
            post = r.json()
            if not post.get("id") or post.get("status") != "publish":
                logger.error("WordPress did not confirm publication")
                return None, None, False
            logger.info(f"✅ Job posted: '{title}' → WP ID {post.get('id')}")
            return post.get("id"), post.get("link"), True
        except Exception as e:
            logger.error(f"Job post attempt {attempt+1} failed: {e}")
            if attempt < 2:
                time.sleep(2 ** attempt)
    return None, None, False

# ════════════════════════════════════════════════════════════════════════════
# STEP 11 — Company details fallback — Google then LinkedIn
# ════════════════════════════════════════════════════════════════════════════
def searchCompanyDetails(companyName: str) -> str:
    try:
        url = "https://www.google.com/search?q=" + requests.utils.quote(companyName + " company about")
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        snippet = (soup.select_one("div.BNeawe") or
                   soup.select_one("span.aCOpRe") or
                   soup.select_one("div.VwiC3b"))
        if snippet and len(snippet.get_text(strip=True)) > 20:
            return snippet.get_text(strip=True)
    except Exception as e:
        logger.error(f"Google search failed for {companyName}: {e}")
    try:
        slug = re.sub(r"[^a-z0-9-]", "-", companyName.lower())
        url = f"https://www.linkedin.com/company/{slug}"
        resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        snippet = (soup.select_one("p.core-section-container__info") or
                   soup.select_one("section.summary p") or
                   soup.find("meta", {"name": "description"}))
        text = (snippet.get("content", "") if snippet and snippet.name == "meta"
                else (snippet.get_text(strip=True) if snippet else ""))
        if text and len(text) > 20:
            return text
    except Exception as e:
        logger.error(f"LinkedIn search failed for {companyName}: {e}")
    return ""

# ════════════════════════════════════════════════════════════════════════════
# STEP 12 — Core processing
# ════════════════════════════════════════════════════════════════════════════
from urllib.parse import urljoin, urlsplit

JOB_BOARD = "https://www.jobberman.com"


def collect_board_urls(max_pages):
    urls = {}
    for page in range(1, (max_pages or 2) + 1):
        listing_url = f"{JOB_BOARD}/jobs?page={page}"
        soup = fetch_board_page(listing_url)
        if not soup:
            break
        count = len(urls)
        for anchor in soup.find_all("a", href=True):
            link = urlsplit(urljoin(listing_url, anchor["href"]))
            if link.netloc == urlsplit(JOB_BOARD).netloc and link.path.startswith("/listings/"):
                urls.setdefault(JOB_BOARD + link.path, None)
        if len(urls) == count:
            break
        time.sleep(1.5)
    return list(urls)


def scrape_board_job(url):
    import json
    from bs4 import BeautifulSoup

    soup = fetch_board_page(url)
    if not soup:
        return None
    entities = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.get_text())
        except ValueError:
            continue
        if isinstance(data, dict):
            entities.extend(data.get("@graph", [data]))
        elif isinstance(data, list):
            entities.extend(data)
    entities = [entity for entity in entities if isinstance(entity, dict)]
    by_id = {entity["@id"]: entity for entity in entities if entity.get("@id")}
    job = next((entity for entity in entities if entity.get("@type") == "JobPosting"), {})
    title = job.get("title", "")
    description = BeautifulSoup(job.get("description") or "", "html.parser").get_text("\n", strip=True)
    if not title or not description:
        return None

    organization = job.get("hiringOrganization") or {}
    organization = by_id.get(organization.get("@id"), organization)
    location = job.get("jobLocation") or {}
    if isinstance(location, list):
        location = next(iter(location), {})
    address = location.get("address") or {}
    education = job.get("educationRequirements") or {}
    qualifications = job.get("qualifications") or ""
    if isinstance(education, dict):
        qualifications = education.get("credentialCategory") or qualifications
    experience = job.get("experienceRequirements") or {}
    if isinstance(experience, dict):
        months = experience.get("monthsOfExperience")
        experience = f"{months} months" if months is not None else ""
    employment = job.get("employmentType") or ""
    if isinstance(employment, list):
        employment = ", ".join(employment)
    logo = organization.get("logo") or ""
    if isinstance(logo, dict):
        logo = logo.get("url") or logo.get("contentUrl") or ""
    return {
        "job_title": title,
        "job_type": employment.replace("_", " ").title(),
        "qualifications": qualifications,
        "experience": experience,
        "location": address.get("addressLocality") or address.get("addressRegion") or 'Nigeria',
        "field": job.get("occupationalCategory") or "",
        "date_posted": (job.get("datePosted") or "")[:10],
        "deadline": (job.get("validThrough") or "")[:10],
        "job_description": description,
        "application": url,
        "company_name": organization.get("name") or "",
        "company_logo": logo,
        "industry": job.get("industry") or "",
        "job_url": url,
    }


def fetch_board_page(url):
    from bs4 import BeautifulSoup

    try:
        response = requests.get(url, timeout=20)
        response.raise_for_status()
    except requests.RequestException as error:
        logger.warning("Job board request failed for %s: %s", url, error)
        return None
    return BeautifulSoup(response.text, "html.parser")


def vacancy_date(value):
    """Accept bare dates and the labels used by MyJobMag exports."""
    value = str(value or "").strip()
    value = re.sub(r"^(?:date posted|posted(?: on)?|expires|deadline|closing date)\s*:\s*",
                   "", value, count=1, flags=re.I)
    if not re.search(r"\b\d{4}\b", value):
        return None
    value = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", value, flags=re.I)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    value = " ".join(value.replace(",", " ").split())
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d %B %Y", "%B %d %Y",
                "%d %b %Y", "%b %d %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def current_vacancies(df, today):
    """Keep original row indices for tracking and prioritize fresh sources."""
    accepted = {}
    for i, row in df.iterrows():
        posted = vacancy_date(row["Date Posted"])
        raw = str(row["Deadline"]).strip() or str(row["Estimated Deadline"]).strip()
        end = vacancy_date(raw)
        if raw and (not end or end < today):
            continue
        if posted and posted > today:
            continue
        if not end and (not posted or (today - posted).days > 30):
            continue
        df.at[i, "Deadline"] = end.isoformat() if end else ""
        accepted[i] = posted or datetime.min.date()
    print(f"Freshness check: {len(accepted)} eligible, {len(df)-len(accepted)} expired or unverified")
    return df.loc[sorted(accepted, key=accepted.get, reverse=True)]


def process_sheet():
    inputs = []
    if SHEET_ID:
        try:
            sheet = map_columns(fetch_sheet_as_df(SHEET_ID, SHEET_GID))
            print_column_mapping(sheet)
            inputs.append(sheet)
        except Exception as error:
            logger.warning("Google Sheet source failed: %s", error)

    processed_ids, processed_urls = load_processed_ids()
    board_rows = []
    for url in collect_board_urls(max_pages=1):
        if url in processed_urls:
            continue
        try:
            job = scrape_board_job(url)
            if job:
                board_rows.append([job.get(key, "") for key in ['job_title', 'job_type', 'qualifications', 'experience', 'location', 'field', 'date_posted', 'deadline', 'job_description', 'application', 'company_url', 'company_name', 'company_logo', 'industry', 'founded', 'company_type', 'website', 'address', 'company_details', 'job_url', 'estimated_deadline', 'salary_range']])
        except (AttributeError, TypeError, ValueError) as error:
            logger.warning("Unexpected vacancy data from %s: %s", url, error)
        time.sleep(1.5)

    inputs.append(pd.DataFrame(board_rows, columns=APPSCRIPT_COLUMNS))
    df = pd.concat(inputs, ignore_index=True).reindex(columns=APPSCRIPT_COLUMNS).fillna("")
    from employer_boards import employer_jobs
    today = datetime.utcnow().date()
    df = current_vacancies(df, today)
    extra = employer_jobs("Nigeria", today, requests.get, processed_urls,
                          df.to_dict("records"))
    if extra:
        # Preserve the original sheet indices for the tracker.
        additions = pd.DataFrame(extra, columns=APPSCRIPT_COLUMNS).fillna("")
        start = max(df.index, default=-1) + 1
        additions.index = range(start, start + len(additions))
        df = current_vacancies(pd.concat([df, additions]), today)
    df.to_csv("jobs.csv", index=False, encoding="utf-8")
    if df.empty:
        logger.info("No eligible vacancies were available from any source.")
    processed_ids, processed_urls = load_processed_ids()
    print(f"📋 {len(processed_ids)} jobs already in tracker.")
    print_tracker_summary()
    processed_companies = set()
    total = len(df)
    posted_count = skipped_count = failed_count = 0
    for idx, row in df.iterrows():
        if posted_count + failed_count >= 40:
            print("Batch limit reached. Remaining jobs will be checked next run.")
            break
        sheet_row   = idx + 2
        title       = sanitize_text(str(row.get("Job Title", "")))
        desc        = sanitize_text(str(row.get("Job Description", "")))
        company     = sanitize_text(str(row.get("Company Name", "")))
        job_url     = sanitize_text(str(row.get("Job URL", "")), is_url=True)
        application = application_contact(row.get("Application", ""))
        job_id      = make_job_id(row, idx)
        print(f"\n{'═'*60}")
        print(f" Row {sheet_row}/{total+1} | Job ID: {job_id}")
        print(f" Title   : {title or '(empty)'}")
        print(f" Company : {company or '(empty)'}")
        print(f"{'═'*60}")
        if not title:
            print(" ⏭ SKIP — empty Job Title.")
            skipped_count += 1; continue
        if not desc:
            print(" ⏭ SKIP — empty Job Description.")
            skipped_count += 1; continue
        if not application:
            print(" ⏭ SKIP — empty Application.")
            skipped_count += 1; continue
        if job_id in processed_ids:
            print(f" ⏭ SKIP — already processed.")
            skipped_count += 1; continue
        if job_url and job_url in processed_urls:
            print(f" ⏭ SKIP — URL already processed.")
            skipped_count += 1; continue
        mark_read(job_id, job_url, title, company, sheet_row)
        processed_ids.add(job_id)
        if job_url:
            processed_urls.add(job_url)
        if company and company not in processed_companies:
            company_data = {
                "company_name":     company,
                "company_logo":     sanitize_text(str(row.get("Company Logo", "")), is_url=True),
                "company_website":  sanitize_text(str(row.get("Company Website", "")), is_url=True),
                "company_industry": sanitize_text(str(row.get("Company Industry", ""))),
                "company_details":  sanitize_text(str(row.get("Company Details", ""))),
            }
            print(f"\n 🏢 Processing company: {company}")
            save_company(company_data)
            processed_companies.add(company)
        print(f"\n ✍️  Paraphrasing with Mistral…")
        new_title = paraphrase_title(title) if MISTRAL_API_KEY else title
        new_desc  = paraphrase_description(desc) if MISTRAL_API_KEY else desc
        mark_paraphrased(job_id)
        from html import escape

        is_email = not application.startswith(("http://", "https://"))
        target = f"mailto:{application}" if is_email else application
        label = "Email your application" if is_email else "Open the application page"
        new_desc += f'<p><strong>How to apply</strong><br><a href="{escape(target, quote=True)}">{label}</a></p>'
        print(f"\n 📤 Posting to WordPress…")
        post_id, post_url, created = save_job(row, new_title, new_desc)
        if post_id:
            mark_posted(job_id, post_id, post_url or "", {
                "description": new_desc,
                "location":    sanitize_text(str(row.get("Job Location", ""))),
                "job_type":    sanitize_text(str(row.get("Job Type", ""))),
            })
            if created:
                posted_count += 1
                print(f" ✅ SUCCESS — WP ID={post_id} 🔗 {post_url}")
            else:
                skipped_count += 1
                print(f"Existing WordPress vacancy: {post_id}")
            append_job_csv(row, new_title, new_desc, post_url)
            push_tracker_now(f"Tracker: posted {job_id}")
        else:
            mark_failed(job_id, "wp_post_failed")
            failed_count += 1
            print(f" ❌ WordPress post failed.")
            push_tracker_now(f"Tracker: failed {job_id}")
        if (idx + 1) % 10 == 0:
            print(f"\n ⏸ Pausing 20s after every 10 jobs…")
            time.sleep(20)
    print(f"\n{'#'*60}")
    print(f" CYCLE COMPLETE ({datetime.now().strftime('%Y-%m-%d %H:%M')})")
    print(f" ✅ Posted  : {posted_count}")
    print(f" ⏭ Skipped : {skipped_count}")
    print(f" ❌ Failed  : {failed_count}")
    print(f"{'#'*60}")
    print_tracker_summary()
    if failed_count and not posted_count:
        raise SystemExit("All WordPress posting attempts failed")

# ════════════════════════════════════════════════════════════════════════════
# STEP 13 — Entry point
# ════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    print(f"\n🚀 {COUNTRY_NAME} MimusJobs — Starting with Mistral API…\n")
    process_sheet()
    print("\n✅ Done. All jobs processed.")
