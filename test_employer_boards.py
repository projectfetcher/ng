"""Offline regression checks. No credentials, downloads or WordPress writes."""
import ast
from datetime import date, datetime
from pathlib import Path
import re
import unittest

import pandas as pd

from employer_boards import GREENHOUSE, employer_jobs, extract

TODAY = date(2026, 12, 26)
TEXT = "Support local customers by phone and respond to their questions. " * 3
JOB = {"title": "Customer Service Associate", "location": "Accra, Ghana",
       "descriptionPlain": TEXT, "isListed": True, "publishedAt": "2026-12-25T00:00:00Z",
       "jobUrl": "https://jobs.ashbyhq.com/M-KOPA/abc-123",
       "applyUrl": "https://jobs.ashbyhq.com/M-KOPA/abc-123/application"}
GREEN = {"id": 345, "internal_job_id": 12, "title": "Operations Associate",
         "location": {"name": "Accra, Ghana"}, "first_published": "2026-12-23T00:00:00Z",
         "content": "&lt;p&gt;" + TEXT + "&lt;/p&gt;",
         "absolute_url": "https://job-boards.greenhouse.io/alxafrica/jobs/345?gh_src=search"}


def functions():
    # run_colab.py initializes models and credentials on import. Isolate pure functions.
    tree = ast.parse(Path(__file__).with_name("run_colab.py").read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {"vacancy_date", "current_vacancies", "application_contact"}]
    env = dict(re=re, datetime=datetime)
    exec(compile(tree, "run_colab.py", "exec"), env)
    return env


class Response:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


class Feeds(unittest.TestCase):
    def test_labels_and_stale_records(self):
        f = functions()
        df = pd.DataFrame([
            ("Posted: Dec 26, 2026", "Expires: 2027-03-25", "2027-03-25"),
            ("Posted: Dec 26, 2026", "Deadline: 2026-12-25", "2027-03-25"),
            ("2026-06-03", "Jun 21, 2026", ""),
            ("Posted: Dec 28, 2026", "", ""),
            ("Posted: Dec 26, 2026", "unknown", "2027-03-25"),
            ("Posted: Dec 24, 2026", "", ""),
        ], columns=["Date Posted", "Deadline", "Estimated Deadline"])
        active = f["current_vacancies"](df, TODAY)
        self.assertEqual(list(active.index), [0, 5])
        self.assertEqual(active.at[0, "Deadline"], "2027-03-25")
        self.assertFalse(f["application_contact"]("bare-domain.example"))

    def test_country_and_contact(self):
        for market in GREENHOUSE:
            post = extract(dict(JOB, location=market), market, "M-KOPA", "M-KOPA", TODAY)
            self.assertEqual(post["Job Location"], market)
            self.assertEqual(functions()["application_contact"](post["Application"]), JOB["applyUrl"])
        for change in (dict(isListed=False), dict(location="Global Remote"), dict(location="Lagos, Nigeria"),
                       dict(address={"postalAddress": {"addressCountry": "NG"}}),
                       dict(jobUrl="https://jobs.ashbyhq.com.fake.invalid/M-KOPA/abc"),
                       dict(jobUrl="http://jobs.ashbyhq.com/M-KOPA/abc"),
                       dict(publishedAt="2026-11-01"), dict(publishedAt="2027-01-01"),
                       dict(descriptionPlain="Incomplete")):
            self.assertIsNone(extract(dict(JOB, **change), "Ghana", "M-KOPA", "M-KOPA", TODAY))

    def test_greenhouse(self):
        for country, boards in GREENHOUSE.items():
            for token, name in boards:
                post = dict(GREEN, location={"name": country},
                            absolute_url=f"https://job-boards.eu.greenhouse.io/{token}/jobs/345")
                row = extract(post, country, token, name, TODAY)
                self.assertEqual(row["Application"], post["absolute_url"])
                self.assertNotIn("<p>", row["Job Description"])
        for change in (dict(internal_job_id=None), dict(first_published=None, updated_at="2026-12-25"),
                       dict(absolute_url="https://job-boards.greenhouse.io/alxafrica/jobs/999"),
                       dict(location={"name": "Nairobi, Kenya"})):
            self.assertIsNone(extract(dict(GREEN, **change), "Ghana", "alxafrica", "ALX Africa", TODAY))

    def test_duplicate_and_failure_isolation(self):
        def get(url, **options):
            self.assertIn("timeout", options)
            self.assertFalse(options["allow_redirects"])
            if "ashbyhq" in url:
                return Response({"jobs": [None, JOB, JOB, dict(JOB, publishedAt="bad date")]})
            if "alxafrica" in url:
                return Response({"jobs": [GREEN, GREEN]})
            raise TimeoutError()
        rows = employer_jobs("Ghana", TODAY, get, set(), [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["Job URL"], GREEN["absolute_url"].split("?")[0])
        self.assertEqual(employer_jobs("Ghana", TODAY, get, {JOB["jobUrl"]}, [rows[1]]), [])

    def test_publication_date_fallback_is_bounded(self):
        calls = []
        def get(url, **options):
            calls.append(url)
            if url.endswith("/345"):
                return Response(GREEN)
            return Response({"jobs": [dict(GREEN, first_published=None)] * 8
                             if "alxafrica" in url else []})
        self.assertEqual(len(employer_jobs("Ghana", TODAY, get, set(), [])), 1)
        self.assertLessEqual(len(calls), 7)


if __name__ == "__main__":
    unittest.main()
