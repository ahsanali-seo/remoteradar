from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..models import RawJob


class Scraper:
    platform: str = ""          # agent card key
    name: str = ""              # label used in the activity feed
    browser_profile: str | None = None   # None = no browser needed

    def run(self, session, log) -> list[RawJob]:  # pragma: no cover - needs a browser
        raise NotImplementedError


def soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html or "", "html.parser")


def clean(s: str | None) -> str:
    return re.sub(r"[ \t\u00a0]+", " ", re.sub(r"\n\s*\n+", "\n", s or "")).strip()


def text_of(el) -> str:
    return clean(el.get_text("\n", strip=True)) if el is not None else ""


def first(el, *selectors: str):
    for sel in selectors:
        found = el.select_one(sel)
        if found is not None:
            return found
    return None


def abs_url(base: str, href: str | None) -> str:
    return urljoin(base, href) if href else ""


_DATE_FMTS = ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y",
              "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d")
_DATE_SUB_RE = re.compile(r"([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}"
                          r"|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})")


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    v = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(v)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    m = _DATE_SUB_RE.search(v)
    candidates = [v, m.group(1)] if m else [v]
    for cand in candidates:
        cand = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", cand).strip()
        for fmt in _DATE_FMTS:
            try:
                return datetime.strptime(cand, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def dedupe_list(jobs: list[RawJob]) -> list[RawJob]:
    seen, out = set(), []
    for j in jobs:
        k = j.url or j.text[:120]
        if k in seen:
            continue
        seen.add(k)
        out.append(j)
    return out
