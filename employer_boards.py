"""Read public employer postings. This module never writes to WordPress."""
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
import logging
import re
from urllib.parse import urlsplit

LOG = logging.getLogger(__name__)
# Only accept explicit markets or unambiguous local cities on the employer's board.
MARKETS = {
    "Ghana": ("GH", "GHA", "Accra", "Kumasi", "Tema", "Takoradi", "Tamale", "Oyarifa"),
    "Kenya": ("KE", "KEN", "Nairobi", "Kisumu", "Mombasa", "Nakuru", "Eldoret", "Kakamega"),
    "Nigeria": ("NG", "NGA", "Lagos", "Abuja", "Ibadan", "Kano", "Port Harcourt"),
}
GREENHOUSE = {
    "Ghana": (("alxafrica", "ALX Africa"), ("beaconpowerservices", "Beacon Power Services")),
    "Nigeria": (("alxafrica", "ALX Africa"), ("beaconpowerservices", "Beacon Power Services")),
    "Kenya": (("oneacrefundglobal", "One Acre Fund"), ("givedirectly", "GiveDirectly")),
}
JOB_HOSTS = {"job-boards.greenhouse.io", "job-boards.eu.greenhouse.io",
             "boards.greenhouse.io", "boards.eu.greenhouse.io"}


class TextOnly(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.hidden = True
        if tag in ("p", "br", "li", "div", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(value):
    parser = TextOnly()
    parser.feed(unescape(value))
    parser.close()
    return "\n".join(" ".join(line.split()) for line in "".join(parser.parts).splitlines()
                     if line.strip())


def local_place(country, label, address=None):
    """Do not infer eligibility from job text, a company's HQ or 'Remote'."""
    label = " ".join((label or "").split())
    if address:
        addr = address.get("postalAddress") or address
        code = (addr.get("addressCountry") or "").strip().casefold()
        if code and code not in {s.casefold() for s in (country, *MARKETS[country][:2])}:
            return ""
        if code:
            city = addr.get("addressLocality")
            return f"{city}, {country}" if city else country
    # Use only the matching part of a multi-country label.
    if re.search(r"\b" + country + r"\b", label, re.I):
        if re.fullmatch(r"[\w .'-]+,\s*" + country, label, re.I):
            return label
        return country
    for city in MARKETS[country][2:]:
        if label.casefold() == city.casefold():
            return f"{city}, {country}"
    return ""


def posted_date(stamp, today):
    if not stamp:
        return ""
    dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    day = dt.astimezone(timezone.utc).date() if dt.tzinfo else dt.date()
    return day.isoformat() if 0 <= (today - day).days <= 30 else ""


def request_json(get, url):
    response = get(url, timeout=(4, 12), allow_redirects=False,
                   headers={"User-Agent": "MimusJobs/1.0 (+https://mimusjobs.com/)",
                            "Accept": "application/json"})
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    result = response.json()
    if not isinstance(result, dict):
        raise ValueError("unexpected response type")
    return result


def extract(job, country, token, company, today):
    """Use the public listing URL as a stable ID, without tracking parameters."""
    title = " ".join(plain(job.get("title", "")).split())
    if not title or title.startswith(("=", "+", "-", "@")):
        return
    if token == "M-KOPA":
        if job.get("isListed") is not True:
            return
        location = next((loc for item in [job, *(job.get("secondaryLocations") or [])]
                         if (loc := local_place(country, item.get("location"), item.get("address")))), "")
        posted = posted_date(job.get("publishedAt"), today)
        url = urlsplit(job.get("jobUrl", ""))
        if (url.scheme != "https" or url.netloc != "jobs.ashbyhq.com" or
                not re.fullmatch(r"/M-KOPA/[a-z0-9-]+/?", url.path, re.I)):
            return
        source = "https://jobs.ashbyhq.com" + url.path.rstrip("/")
        apply = job.get("applyUrl") or ""
        if apply.rstrip("/") != source + "/application":
            # The role page also contains the employer's Application tab.
            apply = source
        description = plain(job.get("descriptionPlain") or job.get("descriptionHtml") or "")
        job_type = {"FullTime": "Full Time", "PartTime": "Part Time",
                    "Intern": "Internship", "Contract": "Contract",
                    "Temporary": "Temporary"}.get(job.get("employmentType"), "")
    else:
        if not job.get("internal_job_id") or not str(job.get("id", "")).isdigit():
            return
        location = local_place(country, job["location"]["name"])
        posted = posted_date(job.get("first_published"), today)
        url = urlsplit(job.get("absolute_url", ""))
        if (url.scheme != "https" or url.netloc not in JOB_HOSTS or
                url.path.rstrip("/") != f"/{token}/jobs/{job['id']}"):
            return
        source = apply = "https://" + url.netloc + url.path.rstrip("/")
        description = plain(job.get("content") or "")
        job_type = ""
    if not location or not posted or len(description) < 120:
        return
    if re.search(r"\b(talent (pool|community)|general application|expression of interest)\b", title, re.I):
        return
    return {"Job Title": title, "Job Type": job_type, "Job Location": location,
            "Company Name": company, "Date Posted": posted, "Application": apply,
            "Job URL": source, "Job Description": description}


def employer_jobs(country, today, get, processed_urls, existing):
    """Read three boards independently. Cap detail lookups and eligible rows per board."""
    feeds = [("M-KOPA", "M-KOPA", "https://api.ashbyhq.com/posting-api/job-board/M-KOPA")]
    feeds += [(token, company, f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")
              for token, company in GREENHOUSE[country]]
    seen = set(processed_urls)
    def signature(row):
        return tuple(re.sub(r"\W+", "", str(row.get(k, "")).casefold())
                     for k in ("Company Name", "Job Title", "Job Location"))
    keys = {signature(row) for row in existing}
    rows = []
    for token, company, endpoint in feeds:
        try:
            payload = request_json(get, endpoint if token == "M-KOPA" else endpoint + "?content=true")
            jobs = payload["jobs"]
            if not isinstance(jobs, list):
                raise ValueError("missing jobs array")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            LOG.warning("%s feed unavailable (%s)", company, type(exc).__name__)
            continue
        details, accepted, rejected = 0, [], 0
        for job in jobs:
            try:
                if token != "M-KOPA" and not job.get("first_published"):
                    if (not job.get("internal_job_id") or not str(job.get("id")).isdigit()
                            or not local_place(country, job["location"]["name"]) or details >= 4):
                        continue
                    details += 1
                    detail = request_json(get, endpoint + "/" + str(job["id"]))
                    if detail.get("id") != job["id"]:
                        continue
                    job = {**job, **detail}
                row = extract(job, country, token, company, today)
                if not row or row["Job URL"] in seen or signature(row) in keys:
                    continue
                seen.add(row["Job URL"])
                keys.add(signature(row))
                accepted.append(row)
            except (OSError, AttributeError, TypeError, ValueError, KeyError, OverflowError):
                rejected += 1
        accepted.sort(key=lambda item: item["Date Posted"], reverse=True)
        rows.extend(accepted[:10])
        LOG.info("%s: %d listed, %d new local candidates, %d malformed or unavailable",
                 company, len(jobs), min(10, len(accepted)), rejected)
    return rows
