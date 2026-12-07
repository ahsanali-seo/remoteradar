"""v6.2: BrightSpyre RSS, Himalayas pagination, board budget isolation helpers."""
from types import SimpleNamespace

from radar.scrapers import international as intl
from radar.scrapers.boards import parse_brightspyre_rss

RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title><![CDATA[Senior SEO Specialist (Orbit Agency) - Lahore]]></title>
<link>https://www.brightspyre.com/opening/seo-123</link></item>
<item><title><![CDATA[Finance Officer (READ Foundation) - Islamabad]]></title>
<link>https://www.brightspyre.com/opening/fin-9</link></item>
<item><title><![CDATA[Technical SEO Lead (Confidential) - Remote]]></title>
<link>https://www.brightspyre.com/opening/seo-124</link></item>
</channel></rss>"""


def test_brightspyre_rss_keeps_seo_with_company_and_city():
    out = parse_brightspyre_rss(RSS)
    assert [o["company"] for o in out] == ["Orbit Agency", "Confidential"]
    assert out[0]["title"] == "Senior SEO Specialist" and out[0]["city"] == "Lahore"
    assert parse_brightspyre_rss("not xml") == []


class _Resp:
    status_code = 200

    def __init__(self, data):
        self._data = data
        self.text = ""

    def json(self):
        return self._data


def _himalayas_job(title, guid):
    return {"title": title, "companyName": "Acme", "guid": guid, "locationRestrictions": [],
            "description": "SEO role", "pubDate": 1796400000}


class _FakeClient:
    def __init__(self):
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        if "cursor=abc" in url:
            return _Resp({"jobs": [_himalayas_job("SEO Lead", "https://himalayas.app/jobs/2")]})
        return _Resp({"jobs": [_himalayas_job("SEO Manager", "https://himalayas.app/jobs/1")],
                      "nextCursor": "abc"})


def test_himalayas_follows_cursor_past_first_20():
    sc = intl.InternationalScraper(client=_FakeClient(), pause=0)
    jobs = sc.run(None, lambda m: None)
    titles = {j.title for j in jobs if j.source == "himalayas"}
    assert {"SEO Manager", "SEO Lead"} <= titles


def test_one_board_crash_does_not_lose_other_boards(monkeypatch):
    from radar import db
    from radar.scrapers.boards import BoardsScraper
    db.init()
    html = ('<html><body><div class="job"><a href="https://www.mustakbil.com/jobs/job/123">SEO Executive</a>'
            '<p>SEO Executive Lahore Remote</p></div></body></html>')

    class FakeSession:
        def __init__(self):
            self.budget = SimpleNamespace(left=50)
            self.platform = "rozee"

        def goto(self, url):
            if "rozee.pk" in url:
                raise RuntimeError("Target crashed")

        def scroll(self, n):
            pass

        def wait_for(self, selector, timeout_ms=8000):
            pass

        def title(self):
            return "Jobs"

        def html(self):
            return html

    sc = BoardsScraper("rozee")
    monkeypatch.setattr(sc.robots, "allowed", lambda url: True)
    monkeypatch.setattr(sc.robots, "wait", lambda url: None)
    monkeypatch.setattr(sc, "_brightspyre_rss", lambda log: [])
    logs = []
    jobs = sc.run(FakeSession(), logs.append)
    assert jobs and jobs[0].source == "rozee"
    assert any("other boards continue" in m for m in logs)


def test_scrape_one_keeps_partial_jobs_on_crash(monkeypatch):
    from contextlib import contextmanager

    import radar.browser as browser_mod
    from radar import db
    from radar.models import RawJob
    from radar.pipeline import scrape_one
    db.init()

    @contextmanager
    def fake_open(profile):
        yield object()

    class FakeSession:
        def __init__(self, platform, ctx, budget):
            pass

    class CrashScraper:
        platform = "rozee"
        browser_profile = "public"
        name = "Rozee & boards"

        def run(self, session, log):
            self.partial = [RawJob(source="rozee", url="https://x.example/1", title="SEO Executive")]
            raise RuntimeError("Target crashed")

    monkeypatch.setattr(browser_mod, "open_browser", fake_open)
    monkeypatch.setattr(browser_mod, "Session", FakeSession)
    out = scrape_one(CrashScraper())
    assert len(out) == 1 and out[0].title == "SEO Executive"


def test_board_direct_fetch_fallback(monkeypatch):
    """Browser page has no listings -> plain fetch harvests them instead."""
    from radar import db
    from radar.scrapers import boards as boards_mod
    from radar.scrapers.boards import BoardsScraper
    db.init()
    listing = ('<html><body><div class="job"><a href="https://www.mustakbil.com/jobs/job/123">SEO Executive</a>'
               '<p>SEO Executive Lahore Remote</p></div></body></html>')

    class EmptySession:
        def __init__(self):
            self.budget = SimpleNamespace(left=50)
            self.platform = "rozee"

        def goto(self, url):
            pass

        def scroll(self, n):
            pass

        def wait_for(self, selector, timeout_ms=8000):
            pass

        def title(self):
            return "Just a moment..."

        def html(self):
            return "<html><body>Please wait</body></html>"

    sc = BoardsScraper("rozee")
    monkeypatch.setattr(sc.robots, "allowed", lambda url: True)
    monkeypatch.setattr(sc.robots, "wait", lambda url: None)
    monkeypatch.setattr(sc, "_brightspyre_rss", lambda log: [])
    monkeypatch.setattr(boards_mod, "fetch_text", lambda client, robots, url: listing)
    logs = []
    jobs = sc.run(EmptySession(), logs.append)
    assert jobs and jobs[0].source == "rozee"
    assert any("Direct fetch:" in m for m in logs)


def test_detail_page_direct_fetch_fallback(monkeypatch):
    """Detail page crashes the browser tab -> plain fetch still saves the job."""
    from radar import db
    from radar.scrapers import boards as boards_mod
    from radar.scrapers.boards import BoardsScraper
    db.init()
    listing = ('<html><body><div class="job"><a href="https://www.mustakbil.com/jobs/job/123">SEO Executive</a>'
               '<p>SEO Executive Lahore Remote</p></div></body></html>')
    detail = '<html><body><h1>SEO Executive</h1><main>SEO Executive Lahore Remote full-time role</main></body></html>'

    class CrashDetailSession:
        def __init__(self):
            self.budget = SimpleNamespace(left=50)
            self.platform = "rozee"

        def goto(self, url):
            if "/jobs/job/" in url:
                raise RuntimeError("Target crashed")

        def scroll(self, n):
            pass

        def wait_for(self, selector, timeout_ms=8000):
            pass

        def title(self):
            return "Jobs"

        def html(self):
            return listing

    sc = BoardsScraper("rozee")
    monkeypatch.setattr(sc.robots, "allowed", lambda url: True)
    monkeypatch.setattr(sc.robots, "wait", lambda url: None)
    monkeypatch.setattr(sc, "_brightspyre_rss", lambda log: [])
    monkeypatch.setattr(boards_mod, "fetch_text", lambda client, robots, url: detail)
    jobs = sc.run(CrashDetailSession(), lambda m: None)
    assert jobs and jobs[0].title == "SEO Executive"


# ---------- v6.5 freshness: real posting dates, old jobs stay out ----------

def test_parse_dt_human_formats():
    from radar.scrapers.base import parse_dt
    assert parse_dt("Nov 13, 2026").date().isoformat() == "2026-11-13"
    assert parse_dt("16 Nov 2026").date().isoformat() == "2026-11-16"
    assert parse_dt("December 5, 2026").date().isoformat() == "2026-12-05"


def test_parse_detail_rozee_posting_date():
    from radar.scrapers.boards import parse_detail
    html = ('<html><body><h1>Senior SEO Manager</h1><main>SEO role Lahore Remote. '
            'Posting Date: Nov 13, 2026 Apply Before: Dec 14, 2026</main></body></html>')
    j = parse_detail(html, "https://www.rozee.pk/job/1", "rozee", {"title": "x", "card": ""}, "Rozee")
    assert j.posted_at is not None and j.posted_at.date().isoformat() == "2026-11-13"


def test_parse_detail_expired_deadline_is_stale():
    from radar.filters import is_fresh
    from radar.scrapers.boards import parse_detail
    html = ('<html><body><h1>SEO Executive</h1><main>SEO role Lahore Remote. '
            'Apply by 1 Nov 2026</main></body></html>')
    j = parse_detail(html, "https://www.mustakbil.com/jobs/job/9", "rozee", {"title": "x", "card": ""}, "Mustakbil")
    assert j.posted_at is not None and not is_fresh(j.posted_at, 7)


def test_board_job_without_date_is_not_fresh():
    from radar.filters import free_filter
    from radar.models import RawJob
    board = RawJob(source="rozee", url="https://x/1", title="SEO Executive",
                   location="Lahore", text="SEO Executive Lahore Remote full-time")
    ok, _ = free_filter(board, 7)
    assert not ok
    social = RawJob(source="facebook", url="https://x/2", title="SEO Executive",
                    location="Lahore", text="SEO Executive Lahore Remote full-time")
    ok2, _ = free_filter(social, 7)
    assert ok2


def test_old_listing_card_skipped_without_detail_fetch(monkeypatch):
    from radar import db
    from radar.scrapers.boards import BoardsScraper
    db.init()
    listing = ('<html><body><div class="job"><a href="https://www.mustakbil.com/jobs/job/55">SEO Team Lead</a>'
               '<p>SEO Team Lead Lahore Remote Posted 19 days ago</p></div></body></html>')

    class ListingSession:
        def __init__(self):
            self.budget = SimpleNamespace(left=50)
            self.platform = "rozee"

        def goto(self, url):
            assert "/jobs/job/" not in url, "old listing detail must not be fetched"

        def scroll(self, n):
            pass

        def wait_for(self, selector, timeout_ms=8000):
            pass

        def title(self):
            return "Jobs"

        def html(self):
            return listing

    sc = BoardsScraper("rozee")
    monkeypatch.setattr(sc.robots, "allowed", lambda url: True)
    monkeypatch.setattr(sc.robots, "wait", lambda url: None)
    monkeypatch.setattr(sc, "_brightspyre_rss", lambda log: [])
    logs = []
    jobs = sc.run(ListingSession(), logs.append)
    assert jobs == []
    assert any("1 old skipped" in m for m in logs)
