"""Public job boards (Indeed PK, Rozee.pk, Mustakbil, BrightSpyre) and company career pages.
No login. Respects robots.txt. Uses a generic link harvester so small layout changes don't break it."""
from __future__ import annotations

import csv
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .. import db
from ..config import settings
from ..dedupe import fingerprints, seen
from ..filters import city_of, is_seo, parse_relative
from ..guard import Blocked, BudgetExhausted
from ..models import RawJob
from .base import Scraper, abs_url, clean, first, parse_dt, soup, text_of

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")

DEFAULT_BOARDS = {
    "indeed": {"platform": "indeed", "label": "Indeed Pakistan",
               "urls": ["https://pk.indeed.com/jobs?q=SEO&l=Lahore&fromage=7",
                        "https://pk.indeed.com/jobs?q=SEO&l=Islamabad&fromage=7",
                        "https://pk.indeed.com/jobs?q=SEO+remote&l=Pakistan&fromage=7"],
               "job_link": r"/viewjob|/rc/clk|/pagead/clk|jk="},
    "rozee": {"platform": "rozee", "label": "Rozee.pk",
              "urls": ["https://www.rozee.pk/job/jsearch/q/seo%20lahore",
                       "https://www.rozee.pk/job/jsearch/q/seo%20islamabad"],
              "job_link": r"rozee\.pk/.+-jobs?-\d+|/job/"},
    "mustakbil": {"platform": "rozee", "label": "Mustakbil",
                  "urls": ["https://www.mustakbil.com/jobs/search?keywords=seo&location=lahore",
                           "https://www.mustakbil.com/jobs/search?keywords=seo&location=islamabad"],
                  "job_link": r"/jobs/\d+|/job/"},
    "brightspyre": {"platform": "rozee", "label": "BrightSpyre",
                    "urls": ["https://resume.brightspyre.com/jobs"],
                    "job_link": r"/jobs/[A-Za-z0-9_-]{8,}"},
}


def load_boards() -> dict:
    """sources/job_boards.csv (platform,name,url,link_pattern) replaces the defaults if present.
    Edit that file if a site changes its search URL."""
    p = settings.sources_dir / "job_boards.csv"
    if not p.exists():
        return DEFAULT_BOARDS
    boards: dict = {}
    with p.open(newline="") as f:
        for r in csv.DictReader(l for l in f if l.strip() and not l.startswith("#")):
            name = (r.get("name") or "").strip()
            label = re.sub(r"\s+(Lahore|Islamabad|Karachi|Rawalpindi)$", "", name, flags=re.I) or r["platform"]
            b = boards.setdefault(label, {"platform": r["platform"].strip(), "label": label,
                                          "urls": [], "job_link": r.get("link_pattern") or None})
            b["urls"].append(r["url"].strip())
    return boards


class Robots:
    def __init__(self):
        self.cache: dict[str, RobotFileParser | None] = {}
        self.last: dict[str, float] = {}

    def allowed(self, url: str) -> bool:
        host = urlsplit(url).netloc
        if host not in self.cache:
            rp = RobotFileParser()
            try:
                r = httpx.get(f"https://{host}/robots.txt", headers={"User-Agent": UA},
                              timeout=15, follow_redirects=True)
                if r.status_code >= 400:
                    self.cache[host] = None       # no robots.txt → allowed
                else:
                    rp.parse(r.text.splitlines())
                    self.cache[host] = rp
            except Exception:
                self.cache[host] = None
        rp = self.cache[host]
        return True if rp is None else rp.can_fetch("*", url) or rp.can_fetch(UA, url)

    def wait(self, url: str, gap: float = 4.0) -> None:
        host = urlsplit(url).netloc
        since = time.time() - self.last.get(host, 0)
        if since < gap:
            time.sleep(gap - since)
        self.last[host] = time.time()


def _card_age_days(card: str) -> int | None:
    """Age in days from a listing card's 'Posted 19 days ago' style text, if present."""
    m = re.search(r"(\d+)\s*(days?|weeks?|months?)\s+ago", card or "", re.I)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    return n * (7 if unit.startswith("week") else 30 if unit.startswith("month") else 1)


def harvest_links(html: str, base: str, job_link: str | None = None, need_seo: bool = True) -> list[dict]:
    """Find job links on any listing page: anchors whose text (or card) mentions SEO."""
    s = soup(html)
    pat = re.compile(job_link, re.I) if job_link else None
    out, seen = [], set()
    for a in s.select("a[href]"):
        href = a.get("href", "")
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        url = abs_url(base, href)
        title = clean(a.get_text(" ", strip=True))
        card = a.find_parent(["li", "article", "tr"]) or a.find_parent("div")
        card_text = text_of(card) if card else title
        if len(card_text) > 1500:
            card_text = title
        if pat and not pat.search(url):
            continue
        if need_seo and not (is_seo(title) or (pat and is_seo(card_text[:400]))):
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append({"url": url, "title": title[:150], "card": card_text[:1200]})
    return out


def parse_detail(html: str, url: str, source: str, hint: dict, where: str) -> RawJob:
    s = soup(html)
    for bad in s.select("script, style, nav, footer, header, noscript, select, option, form, button, "
                        "iframe, svg, [role=dialog], [class*='modal' i], [class*='breadcrumb' i], "
                        "[class*='similar' i], [class*='related' i], [class*='share' i], [class*='alert' i], "
                        "[class*='popup' i], [class*='cookie' i], [id*='ajax' i], [class*='ajax' i]"):
        bad.decompose()
    title = text_of(first(s, "h1")) or hint.get("title", "")
    company = ""
    m = first(s, "[data-company-name]", "[data-testid='inlineHeader-companyName']", ".company-name",
              ".companyName", "[class*='company' i] a", "meta[property='og:site_name']")
    if m is not None:
        company = clean(m.get("content") or m.get_text(" ", strip=True))
    main = first(s, "#jobDescriptionText", "[itemprop='description']", ".jbody", ".job-dtl", ".jobdetail",
                 "[class*='job-description' i]", "[class*='jobDescription' i]", "[class*='description' i]",
                 "main", "article", "body")
    desc = clean_description(text_of(main))[:12000]
    posted = None
    t = s.select_one("time[datetime]")
    if t:
        posted = parse_dt(t.get("datetime"))
    blob = desc + " " + hint.get("card", "")
    if posted is None:
        m2 = re.search(r"(?:posting date|date posted|posted(?: on)?)\s*:?\s*"
                       r"([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}"
                       r"|\d{4}-\d{2}-\d{2})", blob, re.I)
        if m2:
            posted = parse_dt(m2.group(1))
    if posted is None:
        m3 = re.search(r"(\d+)\s*(days?|weeks?|months?)\s+ago", blob[:3000], re.I)
        if m3:
            n, unit = int(m3.group(1)), m3.group(2).lower()
            days = n * (7 if unit.startswith("week") else 30 if unit.startswith("month") else 1)
            posted = datetime.now(timezone.utc) - timedelta(days=days)
    md = re.search(r"(?:apply (?:by|before)|deadline)\s*:?\s*"
                   r"([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",
                   blob, re.I)
    if md:
        dl = parse_dt(md.group(1))
        if dl and dl < datetime.now(timezone.utc):
            posted = dl - timedelta(days=30)  # expired deadline: force stale
    loc = city_of(hint.get("card", "") + " " + desc) or ""
    return RawJob(source=source, url=url, title=title.split("\n")[0][:150], company=company[:120],
                  location=loc, text=(hint.get("card", "") + "\n" + desc).strip(), posted_at=posted,
                  extra={"where": where})


_JUNK_LINE = re.compile(r"(?i)^(you have successfully applied|browse similar jobs|this job is saved|saved jobs|"
                        r"error occurred|ajax messages|home|show more|show less|read more|apply now|"
                        r"login|sign ?up|share|report this job|\d{4}|\d{1,2}|jan|feb|mar|apr|may|jun|jul|aug|"
                        r"sep|oct|nov|dec)\W*$")


def clean_description(text: str) -> str:
    """Drop menu items, button labels and long runs of numbers (date dropdowns) from scraped text."""
    t = re.sub(r"(\b(19|20)\d{2}\b[\s,]*){4,}", " ", text or "")           # 1990 1991 1992 ...
    t = re.sub(r"(\b\d{1,2}\b[\s,]*){8,}", " ", t)                         # 1 2 3 ... 31
    lines = [l.strip() for l in re.split(r"\n|(?<=[.!?])\s{2,}", t)]
    out = [l for l in lines if l and not _JUNK_LINE.match(l)]
    return re.sub(r"[ \t]+", " ", "\n".join(out)).strip()


def fetch_text(client: httpx.Client, robots: Robots, url: str, retries: int = 2) -> str | None:
    """Fetch a public page with bounded retries; HTTP/transport failures stay errors, not page text."""
    if not robots.allowed(url):
        return None
    last_error = None
    for attempt in range(retries + 1):
        robots.wait(url)
        try:
            response = client.get(url)
            if response.status_code == 429 or response.status_code in (500, 502, 503, 504):
                if attempt < retries:
                    retry_after = response.headers.get("Retry-After", "")
                    try:
                        delay = min(15.0, max(1.0, float(retry_after)))
                    except (TypeError, ValueError):
                        delay = min(8.0, 1.5 * (attempt + 1))
                    time.sleep(delay)
                    continue
            response.raise_for_status()
            return response.text
        except httpx.HTTPStatusError as exc:
            last_error = exc
            status = exc.response.status_code if exc.response is not None else 0
            if status not in (429, 500, 502, 503, 504) or attempt >= retries:
                raise
        except httpx.TransportError as exc:
            last_error = exc
            if attempt >= retries:
                raise
        time.sleep(min(8.0, 1.5 * (attempt + 1)))
    if last_error:
        raise last_error
    return None


BRIGHTSPYRE_RSS = "http://feeds.feedburner.com/brightspyre/job"


def parse_brightspyre_rss(xml_text: str) -> list[dict]:
    """BrightSpyre RSS items -> link dicts. Titles look like 'Role (Company) - City'."""
    import xml.etree.ElementTree as ET
    out = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    for it in root.iter("item"):
        title = clean(it.findtext("title") or "")
        link = (it.findtext("link") or "").strip()
        if not link or not is_seo(title):
            continue
        m = re.match(r"^(.*?)\s*\((.*?)\)\s*-\s*(.*)$", title)
        role, company, city = (m.group(1).strip(), m.group(2).strip(), m.group(3).strip()) if m else (title, "", "")
        out.append({"url": link, "title": role[:150], "card": title, "company": company, "city": city})
    return out


class BoardsScraper(Scraper):
    """One instance per platform card: 'indeed' or 'rozee' (Rozee + Mustakbil + BrightSpyre).
    Uses a clean, logged-out browser (JS-heavy sites), falling back to plain HTTP."""
    browser_profile = "public"

    def __init__(self, platform: str):
        self.platform = platform
        self.name = "Indeed" if platform == "indeed" else "Rozee & boards"
        self.robots = Robots()

    def run(self, session, log) -> list[RawJob]:
        jobs: list[RawJob] = []
        self.partial = jobs
        boards = [b for b in load_boards().values() if b.get("platform") == self.platform]
        for b in boards:
            # Each board pauses on its own: one site's CAPTCHA must not stop the others.
            board_key = self.platform + "-" + re.sub(r"[^a-z0-9]+", "-", b["label"].lower()).strip("-")
            ok, why = db.platform_available(board_key)
            if not ok:
                log(f"{b['label']}: skipped ({why})")
                continue
            session.platform = board_key
            try:
                links: list[dict] = []
                for url in b.get("urls", []):
                    if not self.robots.allowed(url):
                        log(f"{b['label']}: robots.txt disallows {url}, skipped")
                        continue
                    if session.budget.left <= 0:
                        break
                    self.robots.wait(url)
                    session.goto(url)
                    if "just a moment" in session.title().lower():
                        log(f"{b['label']}: Cloudflare challenge page; waiting and reloading once")
                        time.sleep(12)
                        try:
                            session.goto(url)
                        except Exception:
                            pass
                    session.wait_for("a[href*='-jobs-'], a[href*='/jobs/job/'], "
                                     "a[href*='/opening/'], a[href*='jk=']")
                    session.scroll(2)
                    try:
                        html = session.html()
                    except Exception:
                        html = ""
                        log(f"{b['label']}: browser page crashed; trying direct fetch")
                    found = harvest_links(html, url, b.get("job_link")) if html else []
                    if not found:
                        if html:
                            log(f"{b['label']}: no listings in browser page "
                                f"(title={session.title()!r}, html={len(html)} chars); trying direct fetch")
                        found = self._fetch_fallback(url, b.get("job_link"), log)
                    links += found
                # Do not spend page views re-opening jobs we have already seen:
                # the budget is for new listings only.
                links = list({h["url"]: h for h in links}.values())  # city searches overlap
                fresh, already, old = [], 0, 0
                for h in links:
                    probe = RawJob(source=self.platform, url=h["url"], title=h.get("title", ""))
                    if seen(fingerprints(probe)):
                        already += 1
                    elif _card_age_days(h.get("card", "")) is not None and \
                            _card_age_days(h.get("card", "")) > settings.max_age_days:
                        old += 1  # listing card already says it is old; save the page view
                    else:
                        fresh.append(h)
                log(f"{b['label']}: {len(links)} SEO listings, {already} already seen, "
                    f"{len(fresh)} new to read, {old} old skipped")
                for h in fresh[: max(0, session.budget.left)]:
                    if not self.robots.allowed(h["url"]):
                        continue
                    self.robots.wait(h["url"])
                    detail_html = None
                    try:
                        session.goto(h["url"])
                        detail_html = session.html()
                    except Exception:
                        detail_html = None
                    if not detail_html:
                        detail_html = self._fetch_detail(h["url"], log)
                    if not detail_html:
                        log(f"{b['label']}: detail page unreachable, skipping one listing")
                        continue
                    jobs.append(parse_detail(detail_html, h["url"], self.platform, h, b["label"]))
            except Blocked:
                log(f"{b['label']}: blocked, this board pauses on its own; the other boards continue")
                continue
            except BudgetExhausted:
                raise
            except Exception as e:
                # A timeout or a crashed tab on one board must not lose the other boards' jobs.
                log(f"SOURCE ERROR {b['label']}: {type(e).__name__}: {str(e)[:120]}; the other boards continue")
                continue
            finally:
                session.platform = self.platform
        if self.platform == "rozee":
            jobs += self._brightspyre_rss(log)
        return jobs

    def _fetch_detail(self, url: str, log=None) -> str | None:
        """Plain-fetch a detail page when the browser tab cannot render it."""
        try:
            with httpx.Client(headers={"User-Agent": UA}, timeout=25, follow_redirects=True) as client:
                return fetch_text(client, self.robots, url)
        except Exception as e:
            if log:
                log(f"SOURCE ERROR {self.name} detail fetch: {type(e).__name__}: {str(e)[:160]}")
            return None

    def _fetch_fallback(self, url: str, job_link, log) -> list[dict]:
        """Some boards serve an empty shell to the browser but real HTML to a plain fetch."""
        try:
            with httpx.Client(headers={"User-Agent": UA}, timeout=25, follow_redirects=True) as client:
                html = fetch_text(client, self.robots, url)
            if not html:
                log("Direct fetch: no page returned")
                return []
            found = harvest_links(html, url, job_link)
            log(f"Direct fetch: {len(found)} SEO listings (html={len(html)} chars)")
            return found
        except Exception as e:
            log(f"SOURCE ERROR direct board fetch: {type(e).__name__}: {str(e)[:160]}")
            return []

    def _brightspyre_rss(self, log) -> list[RawJob]:
        """BrightSpyre's official RSS feed (no browser needed). SEO titles only;
        the detail page is read once for the full text, like a board listing."""
        out: list[RawJob] = []
        try:
            with httpx.Client(headers={"User-Agent": UA}, timeout=25, follow_redirects=True) as client:
                xml_text = fetch_text(client, self.robots, BRIGHTSPYRE_RSS)
                if not xml_text:
                    log("BrightSpyre RSS: unavailable or disallowed by robots.txt")
                    return out
                found = parse_brightspyre_rss(xml_text)
                fresh = []
                for h in found:
                    probe = RawJob(source=self.platform, url=h["url"], title=h.get("title", ""))
                    if not seen(fingerprints(probe)):
                        fresh.append(h)
                log(f"BrightSpyre RSS: {len(found)} SEO jobs, {len(fresh)} new to read")
                for h in fresh:
                    html = fetch_text(client, self.robots, h["url"])
                    if html:
                        out.append(parse_detail(html, h["url"], self.platform, h, "BrightSpyre RSS"))
                    else:
                        out.append(RawJob(source=self.platform, url=h["url"], title=h["title"],
                                          company=h.get("company", ""), location=h.get("city", ""),
                                          text=h.get("card", ""), extra={"where": "BrightSpyre RSS"}))
        except Exception as e:
            log(f"SOURCE ERROR BrightSpyre RSS: {type(e).__name__}: {str(e)[:160]}")
        return out


def read_companies(path=None) -> list[dict]:
    """Load usable career targets; tolerate BOMs, whitespace and comment/placeholder rows."""
    p = path or settings.sources_dir / "companies.csv"
    if not p.exists():
        return []
    with p.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(line for line in f if line.strip() and not line.lstrip().startswith("#"))
        rows = []
        for raw in reader:
            r = {str(k or "").strip().lower(): str(v or "").strip() for k, v in raw.items()}
            company, careers_url = r.get("company", ""), r.get("careers_url", "")
            if not company or not careers_url or company.lower().startswith("example "):
                continue
            if not careers_url.startswith(("https://", "http://")):
                continue
            rows.append({"company": company, "city": r.get("city", ""),
                         "careers_url": careers_url, "website": r.get("website", "")})
    return rows


def parse_careers(html: str, company: dict) -> list[RawJob]:
    """A careers page: every SEO-looking link or heading becomes a candidate."""
    base = company["careers_url"]
    city = company.get("city", "")
    jobs = []
    for h in harvest_links(html, base, None):
        jobs.append(RawJob(source="careers", url=h["url"], title=h["title"],
                           company=company.get("company", ""), location=city,
                           text=h["card"] + f"\nCompany based in {city}.",
                           extra={"where": f"the {company.get('company','')} careers page",
                                  "website": company.get("website", "")}))
    if not jobs:
        s = soup(html)
        for el in s.select("h1, h2, h3, h4, li, strong"):
            t = clean(el.get_text(" ", strip=True))
            if is_seo(t) and len(t) < 160:
                block = text_of(el.find_parent(["section", "article", "div"]) or el)[:1500]
                jobs.append(RawJob(source="careers", url=base, title=t,
                                   company=company.get("company", ""), location=city,
                                   text=block + f"\nCompany based in {city}.",
                                   extra={"where": f"the {company.get('company','')} careers page",
                                          "website": company.get("website", "")}))
                break
    return jobs


def _looks_like_error_page(text: str) -> bool:
    """Reject short gateway/rate-limit pages accidentally returned with HTTP 200."""
    value = (text or "").strip().lower()
    if not value:
        return True
    return bool(re.search(r"^(?:\{\s*[\"']?(?:error|errors)[\"']?\s*:|"
                          r"(?:429\s+too many requests|503\s+service unavailable|"
                          r"502\s+bad gateway|504\s+gateway timeout))", value))


class CareersScraper(Scraper):
    platform = "careers"
    name = "Career pages"
    browser_profile = None   # plain HTTP is enough for most agency sites

    def run(self, session, log) -> list[RawJob]:
        companies = read_companies()
        jobs: list[RawJob] = []
        self.partial = jobs
        if not companies:
            log("SOURCE ERROR: no active companies in sources/companies.csv; add company,city,careers_url,website rows")
            return jobs
        robots = Robots()
        checked = failed = 0
        with httpx.Client(headers={"User-Agent": UA}, timeout=25, follow_redirects=True) as client:
            for c in companies:
                label = c["company"]
                try:
                    html = fetch_text(client, robots, c["careers_url"])
                except Exception as e:
                    failed += 1
                    log(f"SOURCE ERROR {label}: fetching career page ({type(e).__name__}: {str(e)[:160]})")
                    continue
                if html is None:
                    log(f"{label}: skipped (robots.txt disallows the career page)")
                    continue
                checked += 1
                found = parse_careers(html, c)
                jobs.extend(found)
                # For roles found as links, open the detail page once. A failed detail fetch
                # must never replace the listing text with an HTTP/API error response.
                for j in found:
                    if j.url == c["careers_url"] or not robots.allowed(j.url):
                        continue
                    try:
                        d = fetch_text(client, robots, j.url)
                        if d:
                            det = parse_detail(d, j.url, "careers", {"card": j.text}, j.extra["where"])
                            if det.text and not _looks_like_error_page(det.text):
                                j.text = det.text
                            j.posted_at = det.posted_at or j.posted_at
                    except Exception as e:
                        failed += 1
                        log(f"SOURCE ERROR {label}: fetching job detail ({type(e).__name__}: {str(e)[:160]})")
        log(f"{checked}/{len(companies)} career pages checked, {len(jobs)} SEO openings, {failed} fetch errors")
        return jobs
