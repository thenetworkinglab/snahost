# SPDX-License-Identifier: GPL-3.0-or-later
"""The NEWS application: feed parsing, the background service (with fake
fetches; nothing here touches the internet) and the 3270 screens on the
simulated PS/2.  Run:  python3 -m unittest -v"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from snahost import ds3270, llc, newsfeed, sna, termapp       # noqa: E402
from snahost.host import Config                               # noqa: E402
from snahost.newsapp import TITLE, NewsApp, spark             # noqa: E402
from snahost.sna import PIU, RH, TH                           # noqa: E402
from test_loopback import SAMPLE_QUERY_REPLY, Rig             # noqa: E402


def setUpModule():
    """Always UTC: a story's time on screen ("21:00" today, else "28 NOV")
    depends on the time zone, and so does the room left for its title."""
    old = os.environ.get("TZ")

    def restore():
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()
    unittest.addModuleCleanup(restore)
    os.environ["TZ"] = "UTC"
    time.tzset()


RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title><![CDATA[Caf\xc3\xa9 \xe2\x80\x9cnews\xe2\x80\x9d &amp; more \xf0\x9f\x9a\x80]]></title>
<description><![CDATA[<p>First <b>para</b>.</p><p>Second &mdash; part.</p>]]></description>
<link>https://example.com/1</link><pubDate>Sat, 28 Nov 2026 20:00:00 GMT</pubDate></item>
<item><title>Older story</title><link>https://example.com/2</link>
<pubDate>Fri, 27 Nov 2026 08:00:00 +0000</pubDate></item>
<item><title></title></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Atom entry</title><link href="https://example.org/a"/>
<updated>2026-11-28T21:00:00Z</updated><summary>Short &lt;i&gt;sum&lt;/i&gt;</summary></entry>
</feed>"""

WEATHER = json.dumps({
    "current": {"temperature_2m": 9.6, "weather_code": 61,
                "wind_speed_10m": 12.4},
    "daily": {"time": ["2026-11-28", "2026-11-29", "2026-11-30"],
              "weather_code": [61, 3, 0],
              "temperature_2m_max": [10.1, 9.0, 8.2],
              "temperature_2m_min": [6.3, 5.0, 2.1],
              "sunrise": ["2026-11-28T07:39", "2026-11-29T07:40", ""],
              "sunset": ["2026-11-28T16:20", "2026-11-29T16:19", ""]},
    "timezone": "Europe/London"}).encode()


def quote_json(price, closes):
    return json.dumps({"chart": {"result": [{
        "meta": {"regularMarketPrice": price, "currency": "USD"},
        "indicators": {"quote": [{"close": closes}]}}]}}).encode()


PARA = ("The council met on Tuesday evening and agreed, after a long "
        "debate about the budget, to keep the library open on Sundays. ")
ARTICLE = ("""<html><head><meta charset="utf-8"><title>T</title>
<script>var p = "<p>not this</p>";</script></head><body>
<nav><p>Home | World | Business | Sport and everything else here</p></nav>
<p>Sign up for our newsletter to get the best stories every morning.</p>
<article><h1>Headline</h1>
<figure><figcaption><p>A photograph of the council chamber, taken last week by our staff</p></figcaption></figure>
""" + "".join("<p>%s Paragraph %d &amp; more.</p>\n" % (PARA * 2, i)
              for i in range(1, 9)) + """
<p>Advertisement: buy something you do not need from somebody today</p>
</article><footer><p>Copyright 2026 The Example Times, all rights reserved.</p></footer>
</body></html>""").encode()


# Bluesky's public author feed: a post, a repost, a reply, a labelled
# post, a picture alone, and an older post
BSKY = json.dumps({"feed": [
    {"post": {"uri": "at://did:plc:x/app.bsky.feed.post/3abc",
              "author": {"handle": "news.example"},
              "record": {"text": "Launch moved to Friday \U0001F680\n\n"
                                 "Weather at the pad.",
                         "createdAt": "2026-11-28T22:00:00.000Z"}}},
    {"post": {"uri": "at://did:plc:y/app.bsky.feed.post/3rep",
              "author": {"handle": "someone.else"},
              "record": {"text": "Not theirs", "createdAt":
                         "2026-11-28T23:00:00Z"}},
     "reason": {"$type": "app.bsky.feed.defs#reasonRepost"}},
    {"post": {"uri": "at://did:plc:x/app.bsky.feed.post/3rpl",
              "author": {"handle": "news.example"},
              "record": {"text": "A reply", "reply": {},
                         "createdAt": "2026-11-28T23:00:00Z"}}},
    {"post": {"uri": "at://did:plc:x/app.bsky.feed.post/3lab",
              "author": {"handle": "news.example"},
              "labels": [{"val": "graphic-media"}],
              "record": {"text": "Labelled", "createdAt":
                         "2026-11-28T23:00:00Z"}}},
    {"post": {"uri": "at://did:plc:x/app.bsky.feed.post/3pic",
              "author": {"handle": "news.example"},
              "record": {"text": "", "createdAt": "2026-11-28T23:00:00Z"}}},
    {"post": {"uri": "at://did:plc:x/app.bsky.feed.post/3old",
              "author": {"handle": "news.example"},
              "record": {"text": "Older post",
                         "createdAt": "2026-11-26T10:00:00Z"}}}]}).encode()

# a Mastodon server's statuses: a post with a hashtag, a mention and a
# link, one behind a content warning, a boost, and a reply
MASTO = json.dumps([
    {"created_at": "2026-11-28T21:30:00.000Z", "visibility": "public",
     "url": "https://social.example/@desk/1", "spoiler_text": "",
     "reblog": None, "in_reply_to_id": None,
     "content": '<p>New <a href="https://social.example/tags/Release" '
                'class="mention hashtag">#<span>Release</span></a> with '
                '<span class="h-card"><a href="https://x.example/@ann" '
                'class="u-url mention">@<span>ann</span></a></span>:</p>'
                '<p>See <a href="https://example.net/a/very/long/path">'
                '<span class="invisible">https://</span><span '
                'class="ellipsis">example.net/a/very/lo</span><span '
                'class="invisible">ng/path</span></a></p>'},
    {"created_at": "2026-11-28T20:00:00.000Z", "visibility": "public",
     "url": "https://social.example/@desk/2", "spoiler_text": "Spoilers",
     "reblog": None, "in_reply_to_id": None, "content": "<p>Hidden</p>"},
    {"created_at": "2026-11-28T23:00:00.000Z", "visibility": "public",
     "url": "https://social.example/@desk/3", "spoiler_text": "",
     "reblog": {"id": "9"}, "in_reply_to_id": None, "content": ""},
    {"created_at": "2026-11-28T23:00:00.000Z", "visibility": "public",
     "url": "https://social.example/@desk/4", "spoiler_text": "",
     "reblog": None, "in_reply_to_id": "1", "content": "<p>Reply</p>"},
]).encode()

SOCIAL = ["@news.example", "@desk@social.example"]


def fake_fetch(fail=(), seen=None):
    def fetch(url):
        if seen is not None:
            seen.append(url)
        for bad in fail:
            if bad in url:
                raise OSError("unreachable")
        if "public.api.bsky.app" in url:
            return BSKY
        if "/api/v1/accounts/lookup" in url:
            return b'{"id": "42", "acct": "desk"}'
        if "/api/v1/accounts/42/statuses" in url:
            return MASTO
        if "example.com/1" in url:
            return ARTICLE
        if "example.com/2" in url:
            return b"<html><body><p>Too short.</p></body></html>"
        if "open-meteo" in url:
            return WEATHER
        if "finance.yahoo" in url:
            return quote_json(248.08, [240, 241, None, 243.47, 248.08])
        if "hnrss" in url:
            return ATOM
        return RSS
    return fetch


def service(fail=(), **cfg):
    s = newsfeed.NewsService(dict(newsfeed.DEFAULTS, **cfg),
                             fetch=fake_fetch(fail), clock=lambda: 1000.0)
    for kind in ("weather", "markets", "news", "social"):
        s.refresh(kind)
    return s


class SocialTests(unittest.TestCase):
    """Bluesky and Mastodon posts, from their public APIs."""

    def test_names(self):
        acct = newsfeed.social_account
        self.assertEqual(acct("@News.Example"), ("bsky", "news.example", ""))
        self.assertEqual(acct("did:plc:abc123"), ("bsky", "did:plc:abc123", ""))
        self.assertEqual(acct("@desk@Social.Example"),
                         ("masto", "desk", "social.example"))
        for bad in ("@nodot", "@two words", "@a@nodot", "@a@b@c.example",
                    "@x@did:plc:abc", "@x/../y.example"):
            with self.assertRaises(ValueError, msg=bad):
                acct(bad)

    def test_bluesky(self):
        posts = newsfeed.parse_bluesky(BSKY, "news.example")
        self.assertEqual([p.summary for p in posts],
                         ["Launch moved to Friday\n\nWeather at the pad.",
                          "Older post"])
        p = posts[0]
        self.assertEqual((p.source, p.title, p.kind),
                         ("BSKY", "@news.example", "post"))
        self.assertEqual(p.link,
                         "https://bsky.app/profile/news.example/post/3abc")
        self.assertEqual(time.strftime("%Y-%m-%d %H:%M",
                                       time.gmtime(p.when)),
                         "2026-11-28 22:00")
        self.assertIn("filter=posts_no_replies",
                      newsfeed.bluesky_url("news.example"))

    def test_mastodon(self):
        posts = newsfeed.parse_mastodon(MASTO, "@desk@social.example")
        self.assertEqual([p.summary for p in posts], [
            "New #Release with @ann:\n\nSee example.net/a/very/lo...",
            "CW: Spoilers"])
        self.assertEqual((posts[0].source, posts[0].title, posts[0].link),
                         ("MASTO", "@desk@social.example",
                          "https://social.example/@desk/1"))

    def test_the_service(self):
        seen = []
        svc = newsfeed.NewsService(
            dict(newsfeed.DEFAULTS, social=SOCIAL + ["not a name"]),
            fetch=fake_fetch(seen=seen), clock=lambda: 1000.0)
        with self.assertLogs("snahost", "INFO") as logs:
            svc.refresh("social")
        self.assertIn("not a name", "\n".join(logs.output))
        posts = svc.social.data
        self.assertEqual([p.summary[:12] for p in posts],      # newest first
                         ["Launch moved", "New #Release", "CW: Spoilers",
                          "Older post"])
        self.assertEqual(svc.social.error, "")
        svc.refresh("social")
        self.assertEqual(sum("lookup" in u for u in seen), 1)  # looked up once
        svc.want_article(posts[0])                 # no web pages for posts
        self.assertEqual(svc.article_queue, [])

    def test_one_account_failing_leaves_the_others(self):
        svc = service(fail=("bsky",), social=SOCIAL)
        self.assertEqual({p.source for p in svc.social.data}, {"MASTO"})
        self.assertEqual(svc.social.error, "")
        svc = service(fail=("bsky", "social.example"), social=SOCIAL)
        self.assertIn("unreachable", svc.social.error)

    def test_none(self):
        svc = service()
        self.assertEqual(svc.social.data, [])
        self.assertEqual(svc.social.error, "")


class ParseTests(unittest.TestCase):
    def test_clean_text(self):
        self.assertEqual(newsfeed.clean_text(
            "<p>Café “x” &amp; y—z \U0001F680</p>"),
            'Café "x" & y-z')
        self.assertEqual(newsfeed.clean_text("naĩve Łódź"),
                         "naive Lódz")          # cp037 has o-acute
        self.assertEqual(newsfeed.clean_text(None), "")
        for ch in newsfeed.clean_text("A éüß€°"):
            ch.encode("cp037")                       # all showable

    def test_rss(self):
        got = newsfeed.parse_feed(RSS, "BBC")
        self.assertEqual(len(got), 2)                # the empty title is dropped
        self.assertEqual(got[0].title, 'Café "news" & more')
        self.assertEqual(got[0].summary, "First para . Second - part.")
        self.assertEqual(got[0].link, "https://example.com/1")
        self.assertGreater(got[0].when, got[1].when)

    def test_atom(self):
        got = newsfeed.parse_feed(ATOM, "HN")
        self.assertEqual((got[0].title, got[0].link, got[0].summary),
                         ("Atom entry", "https://example.org/a", "Short sum"))
        self.assertIsNotNone(got[0].when)

    def test_weather_and_quote(self):
        w = newsfeed.parse_weather(WEATHER, "SOMEWHERE")
        self.assertEqual((w.temp, w.sky, len(w.days)), (9.6, "LIGHT RAIN", 3))
        self.assertEqual((w.tz, w.sun), ("Europe/London", ("07:39", "16:20")))
        q = newsfeed.parse_quote(quote_json(248.08, [240, None, 243.47, 248.08]),
                                 "IBM", {})
        self.assertEqual(q.closes, [240, 243.47, 248.08])
        self.assertAlmostEqual(q.change, 248.08 - 243.47)
        self.assertAlmostEqual(q.pct, (248.08 - 243.47) / 243.47 * 100)
        self.assertEqual(newsfeed.parse_quote(
            quote_json(1.0, [1.0]), "^GSPC", newsfeed.DEFAULTS["names"]).name,
            "S&P 500")

    def test_spark(self):
        self.assertEqual(spark([1, 2, 3, 4, 5, 6], 6), "▁▁▄▄██")
        self.assertEqual(spark([5, 5, 5], 6), "▄▄▄")
        self.assertEqual(spark([5], 6), "")


class ServiceTests(unittest.TestCase):
    def test_refresh_and_newest_first(self):
        s = service()
        self.assertEqual(s.weather.data.place, "POUGHKEEPSIE NY")
        self.assertEqual(len(s.markets.data), len(newsfeed.DEFAULTS["tickers"]))
        times = [x.when for x in s.news.data]
        self.assertEqual(times, sorted(times, reverse=True))
        self.assertEqual(s.news.data[0].source, "HN")      # 21:00, the newest
        self.assertEqual(s.version, 4)         # weather, markets, news, social

    def test_a_busy_feed_is_capped(self):
        s = service(per_feed=1)
        self.assertEqual(sorted(x.source for x in s.news.data),
                         ["BBC", "GUARD", "HN", "NPR"])  # one each, by time

    def test_failure_keeps_the_old_data_and_marks_it_stale(self):
        s = service()
        s.fetch = fake_fetch(fail=("open-meteo",))
        s.refresh("weather")
        self.assertTrue(s.weather.stale)
        self.assertIsNotNone(s.weather.data)
        s.fetch = fake_fetch()
        s.refresh("weather")
        self.assertFalse(s.weather.stale)

    def test_one_bad_feed_does_not_lose_the_rest(self):
        s = service(fail=("bbci",))
        self.assertNotIn("BBC", {x.source for x in s.news.data})
        self.assertFalse(s.news.stale)
        self.assertTrue(service(fail=("bbci", "guardian", "npr", "hnrss"))
                        .news.stale)

    def test_config_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "news.json")
            with open(path, "w") as f:
                json.dump({"location": {"name": "Somewhere", "lat": 1,
                                        "lon": 2}, "tickers": ["IBM"],
                           "refresh": {"news": 60}}, f)
            cfg = newsfeed.load_config(path)
        self.assertEqual(cfg["location"]["name"], "Somewhere")
        self.assertEqual(cfg["tickers"], ["IBM"])
        self.assertEqual(cfg["refresh"]["news"], 60)
        self.assertEqual(cfg["refresh"]["weather"], 900)       # default kept
        self.assertEqual(cfg["feeds"], newsfeed.DEFAULTS["feeds"])
        self.assertEqual(newsfeed.load_config("/nonexistent/news.json")
                         ["tickers"], newsfeed.DEFAULTS["tickers"])


INPUT = 23 * 80 + 6


class ScreenTests(unittest.TestCase):
    def connect(self, svc=None, **cfg):
        cfg.setdefault("uss", True)
        rig = Rig(Config(news=svc or service(), **cfg))
        rig.bring_up()
        self.assertIn("LOGON APPLID(NEWS)", rig.pc.screens[-1])
        rig.pc.snf += 1
        rig.pc.link.send_data(PIU(TH(daf=0x00, oaf=0x02, snf=rig.pc.snf),
                                  RH(cat=sna.CAT_FMD, dr1=True),
                                  b"LOGON APPLID(NEWS)".decode()
                                  .encode("cp037")).encode())
        rig.pump()
        rig.advance(1.0)
        return rig

    @staticmethod
    def app(rig):
        return next(iter(rig.host.pus.values())).lus[2].app

    @staticmethod
    def attn(rig):
        rig.pc.snf += 1
        daf, oaf, odai = rig.pc.lulu
        rig.pc.link.send_data(PIU(
            TH(daf=oaf, oaf=daf, snf=rig.pc.snf, efi=True),
            RH(cat=sna.CAT_DFC, fi=True, dr1=True),
            bytes([0xC9, 0x00, 0x01, 0x00, 0x00])).encode())
        rig.pump()

    def test_live_dashboard(self):
        rig = self.connect()
        app = self.app(rig)
        self.assertIsInstance(app, NewsApp)
        screen = rig.pc.screens[-1]
        for text in (TITLE, "WEATHER: POUGHKEEPSIE NY", "LIGHT RAIN",
                     "MARKETS (DELAYED)", "IBM", "248.08", "HEADLINES",
                     'Café "news"', "Atom entry", "LIVE"):
            self.assertIn(text, screen)
        self.assertTrue(rig.pc.host_may_send)     # snahost keeps the direction
        self.assertEqual(rig.pc.violations, [])
        # the clock ticks: a one-row Write each second
        t = [5000.0]
        app.wall = lambda: t[0]
        n = len(rig.pc.raw_streams)
        rig.advance(0.2)
        t[0] += 1
        rig.advance(0.2)
        self.assertGreater(len(rig.pc.raw_streams), n)
        self.assertEqual(rig.pc.raw_streams[-1][0], ds3270.CMD_WRITE)
        # only the clock row and the crawl row: no full redraws
        self.assertLess(len(rig.pc.raw_streams[-1]), 260)
        # new data redraws without being asked
        app.service.version += 1
        rig.advance(0.2)
        self.assertIn("HEADLINES", rig.pc.screens[-1])
        self.assertEqual(rig.pc.violations, [])

    def test_attn_then_keys(self):
        rig = self.connect()
        self.attn(rig)
        self.assertFalse(rig.pc.host_may_send)    # keyboard handed over
        self.assertIn("PF3=Logoff", rig.pc.screens[-1])
        rig.pc.type_enter("2", field_addr=INPUT)
        rig.pump()
        story = rig.pc.screens[-1]
        self.assertIn("STORY 2 OF", story)
        self.assertIn("https://example", story)
        rig.pc.press(0xF3)                        # PF3: back to the headlines
        rig.pump()
        self.assertIn("HEADLINES", rig.pc.screens[-1])
        rig.pc.type_enter("99", field_addr=INPUT)
        rig.pump()
        self.assertIn("There is no story 99.", rig.pc.screens[-1])
        rig.pc.press(0xC1)                        # PF13: live again
        rig.pump()
        self.assertTrue(rig.pc.host_may_send)
        self.assertIn("LIVE", rig.pc.screens[-1])
        self.attn(rig)
        rig.pc.press(0xF3)                        # PF3: log off
        rig.pump()
        self.assertIn("UNBIND", rig.pc.requests)
        self.assertEqual(rig.pc.violations, [])

    def test_missing_data_says_so(self):
        svc = newsfeed.NewsService(dict(newsfeed.DEFAULTS),
                                   fetch=fake_fetch(fail=("open-meteo",
                                                          "yahoo", "bbci",
                                                          "guardian", "npr",
                                                          "hnrss")))
        svc.refresh("weather")
        rig = self.connect(svc)
        screen = rig.pc.screens[-1]
        self.assertIn("NO DATA: unreachable", screen)
        self.assertIn("LOADING...", screen)       # markets not tried yet

    def test_big_screen(self):
        rig = Rig(Config(news=service(), uss=True, screen="auto"))
        rig.pc.buffer = ds3270.ScreenBuffer(alt=(43, 80))
        rig.pc.query_reply = SAMPLE_QUERY_REPLY
        rig.bring_up()
        rig.pc.snf += 1
        rig.pc.link.send_data(PIU(TH(daf=0x00, oaf=0x02, snf=rig.pc.snf),
                                  RH(cat=sna.CAT_FMD, dr1=True),
                                  "LOGON APPLID(NEWS)".encode("cp037"))
                              .encode())
        rig.pump()
        rig.advance(1.0)
        self.assertEqual((rig.pc.buffer.rows, rig.pc.buffer.cols), (43, 80))
        lines = rig.pc.screens[-1].split("\n")
        self.assertTrue(any("HEADLINES" in x for x in lines))
        self.assertIn("LIVE", lines[41])          # status on the second last row

    def test_box_drawing_with_and_without_ge(self):
        rig = self.connect()
        app = self.app(rig)
        streams = []
        app.port = type("P", (), {
            "send_3270": lambda self_, s, cd=True: streams.append(s),
            "has_direction": True, "screen_size": (24, 80),
            "alt_screen": False, "name": "LU02", "caps": None})()
        app._send(final=False, full=True)
        self.assertNotIn(bytes([ds3270.GE]), streams[-1])       # no GE: +-|
        app.port.caps = type("C", (), {"graphic_escape": True})()
        app._send(final=False, full=True)
        self.assertIn(bytes([ds3270.GE, ds3270.GE_CP310["┌"]]), streams[-1])


class ArticleTests(unittest.TestCase):
    def test_extract_keeps_the_story_and_drops_the_rest(self):
        text = newsfeed.extract_article(ARTICLE)
        paras = text.split("\n\n")
        self.assertEqual(len(paras), 8)
        self.assertTrue(paras[0].startswith("The council met"))
        self.assertIn("Paragraph 8 & more.", paras[-1])
        for junk in ("not this", "Home |", "Sign up", "photograph",
                     "Advertisement", "Copyright"):
            self.assertNotIn(junk, text)

    def test_extract_gives_up_on_thin_pages(self):
        self.assertEqual(newsfeed.extract_article(
            b"<html><body><p>Too short.</p></body></html>"), "")
        self.assertEqual(newsfeed.extract_article(b"\xff\xfe<<<"), "")

    def test_the_service_fetches_pages_in_the_background(self):
        svc = service()
        stories = svc.news.data
        self.assertTrue(svc.article_queue)          # queued by the refresh
        first = next(s for s in stories if s.link.endswith("/1"))
        self.assertEqual(svc.text_for(first), first.summary)
        other = next(s for s in stories if s.link.endswith("/2"))
        svc.want_article(other)                     # wanted: goes first
        self.assertEqual(svc.article_queue[0], other.link)
        while svc.fetch_article():
            pass
        self.assertTrue(svc.has_article(first))
        self.assertTrue(svc.text_for(first).startswith("The council met"))
        self.assertFalse(svc.has_article(other))    # too short: the summary
        self.assertEqual(svc.text_for(other), other.summary)
        self.assertFalse(svc.fetch_article())

    def test_a_site_that_refuses_pages_gives_headlines_only(self):
        svc = service()
        svc.article_queue.sort(key=lambda k: "example.com" not in k)
        def fetch(url):
            calls.append(url)
            raise OSError("curl: (56) The requested URL returned error: 403")
        calls, svc.fetch = [], fetch
        with self.assertLogs("snahost", "INFO") as logs:
            self.assertTrue(svc.fetch_article())
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("example.com refuses", logs.output[0])
        def theirs(queue):
            return [k for k in queue if newsfeed.site(k) == "example.com"]
        self.assertEqual(theirs(svc.article_queue), [])  # the rest dropped
        self.assertTrue(svc.article_queue)          # other sites still asked
        story = next(s for s in svc.news.data if "example.com" in s.link)
        svc.want_article(story)                     # not asked again
        svc._queue_articles(svc.news.data)
        self.assertEqual(theirs(svc.article_queue), [])
        self.assertEqual(svc.text_for(story), story.summary)

    def test_a_401_is_given_more_tries(self):
        svc = service()
        svc.article_queue.sort(key=lambda k: "example.com" not in k)
        svc.article_queue[2:2] = ["https://example.com/%d" % n
                                  for n in range(3, 7)]
        errors = ["401", "401", None, "401", "401", "401"]
        def fetch(url):
            calls.append(url)
            code = errors.pop(0)
            if code is None:
                return ARTICLE
            raise OSError("curl: (22) The requested URL returned error: "
                          + code)
        calls, svc.fetch = [], fetch
        with self.assertLogs("snahost", "INFO") as logs:
            for _ in range(5):
                svc.fetch_article()
        # two 401s, a page (the count starts again), two more: still asked
        self.assertEqual(len(calls), 5)
        self.assertNotIn("example.com", svc.refused)
        self.assertFalse(any("refuses" in m for m in logs.output))
        self.assertTrue(svc.articles[calls[2]])
        with self.assertLogs("snahost", "INFO") as logs:
            svc.fetch_article()                     # the third in a row
        self.assertIn("example.com", svc.refused)
        self.assertIn("(401)", logs.output[-1])

    def test_articles_off(self):
        svc = service(articles=False)
        self.assertEqual(svc.article_queue, [])
        svc.want_article(svc.news.data[0])
        self.assertEqual(svc.article_queue, [])


class WideScreenTests(unittest.TestCase):
    """27x132: a third panel beside the weather and markets: world
    clocks, or (if asked for) taking turns with the network."""

    def draw(self, now, host=None, cols=132, **display):
        from types import SimpleNamespace as NS
        svc = service(display=quick(**display))
        port = NS(name="TN1", host=host, clock=lambda: now,
                  screen_size=(27, cols), alt_screen=True, caps=None)
        # Sunday 2026-11-29 12:30 UTC
        app = NewsApp("NEWS", port, svc, wall=lambda: 1795955400.0)
        app._layout(27, cols, True)
        app.live = False                     # the dashboard
        return app._draw().vt.text().split("\n")

    def fake_host(self):
        from types import SimpleNamespace as NS
        lu = NS(name="LU02", state="DATA", applid="NEWS",
                screen_size=(32, 80))
        idle = NS(name="LU03", state="ACTIVE", applid="", screen_size=(24, 80))
        pu = NS(name="PU@00:00:01", state="ACTIVE", peer_xid=b"\x02\x00",
                lus={2: lu, 3: idle})
        tn = NS(port=2323, sessions=[NS(name="TN1", applid="NEWS",
                                        screen_size=(27, 132))])
        return NS(pus={1: pu}, tn=tn, frames_in=1204, frames_out=3377,
                  pius_in=88, pius_out=91)

    def test_world_clocks_and_sunrise(self):
        rows = self.draw(5.0, side_secs=20)
        top = "\n".join(rows[2:11])
        self.assertIn("WORLD CLOCKS", top)
        self.assertIn("POUGHKEEPSIE", top)     # the weather's place first
        self.assertRegex(top, r"POUGHKEEPSIE +12:30 SUN")   # its zone: London
        self.assertRegex(top, r"TOKYO +21:30 SUN")
        self.assertRegex(top, r"LOS ANGELES +04:30 SUN")
        self.assertIn("SUNRISE 07:39  SUNSET 16:20  DAYLIGHT 8:41", top)
        self.assertIn("MARKETS", top)
        self.assertNotIn("NETWORK", top)

    def test_network_takes_its_turn(self):
        rows = self.draw(25.0, host=self.fake_host(), side_secs=20,
                         side=["clocks", "network"])
        top = "\n".join(rows[2:11])
        self.assertIn("NETWORK", top)
        self.assertNotIn("WORLD CLOCKS", top)
        self.assertRegex(top, r"PU@00:00:01 +ACTIVE +PU 2.0")
        self.assertRegex(top, r"LU02 +NEWS +32x80")
        self.assertNotIn("LU03", top)           # not in session
        self.assertRegex(top, r"TN3270 +PORT 2323 +1 SESSION ")
        self.assertRegex(top, r"TN1 +NEWS +27x132")
        self.assertIn("FRAMES IN 1,204 OUT 3,377  PIUS IN 88 OUT 91", top)

    def test_no_network_unless_asked_for(self):
        rows = self.draw(25.0, host=self.fake_host(), side_secs=20)
        top = "\n".join(rows[2:11])
        self.assertIn("WORLD CLOCKS", top)
        self.assertNotIn("NETWORK", top)
        rows = self.draw(5.0, host=self.fake_host(), side="network")
        self.assertIn("NETWORK", "\n".join(rows[2:11]))

    def test_eighty_columns_have_no_third_panel(self):
        rows = self.draw(5.0, cols=80)
        top = "\n".join(rows[2:11])
        self.assertNotIn("WORLD CLOCKS", top)
        self.assertTrue(all(len(r.rstrip()) <= 80 for r in rows))


class OrbitTests(unittest.TestCase):
    """LIVE mode moves the boxes round the screen, clockwise, a step each
    time the dashboard comes back; the title bar goes to the bottom for
    the second half of the round."""
    LONG = ("Expired driver's licences found to have been improperly shared "
            "in ten more prefectures, ministry says after audit of records")

    def draw(self, pos, rows=41, cols=132):
        import dataclasses
        from types import SimpleNamespace as NS
        svc = service(display=quick(crawl_cps=0))
        svc.news.data = [dataclasses.replace(s, title=self.LONG) if k == 0
                         else s for k, s in enumerate(svc.news.data)]
        port = NS(name="TN1", host=None, clock=lambda: 5.0,
                  screen_size=(rows, cols), alt_screen=True, caps=None)
        app = NewsApp("NEWS", port, svc, wall=lambda: 1795955400.0)
        app._layout(rows, cols, True)
        app.orbit_i = ["top", "right", "bottom", "left"].index(pos)
        return app._draw().vt.text().split("\n")

    @staticmethod
    def at(rows, text):
        """(row, column) where text first appears."""
        for r, line in enumerate(rows):
            if text in line:
                return r, line.index(text)
        return None

    def test_four_places(self):
        last = 41 - 3                              # the drawing's last row
        rows = self.draw("top")
        self.assertEqual(self.at(rows, TITLE), (0, 1))
        self.assertEqual(self.at(rows, "WEATHER")[0], 2)
        self.assertLess(self.at(rows, "WEATHER")[0], self.at(rows, "HEADLINES")[0])
        rows = self.draw("right")
        self.assertEqual(self.at(rows, TITLE), (0, 1))
        self.assertEqual(self.at(rows, "HEADLINES"), (2, 3))
        self.assertEqual(self.at(rows, "WEATHER"), (2, 132 - 46 + 3))
        self.assertGreater(self.at(rows, "MARKETS")[0], 2)    # stacked
        self.assertGreater(self.at(rows, "WORLD CLOCKS")[0],
                           self.at(rows, "MARKETS")[0])
        rows = self.draw("bottom")
        self.assertEqual(self.at(rows, TITLE), (last, 1))
        self.assertEqual(self.at(rows, "HEADLINES")[0], 0)
        self.assertGreater(self.at(rows, "WEATHER")[0], self.at(rows, "6 ")[0])
        rows = self.draw("left")
        self.assertEqual(self.at(rows, TITLE), (last, 1))
        self.assertEqual(self.at(rows, "WEATHER"), (0, 3))
        self.assertEqual(self.at(rows, "HEADLINES"), (0, 46 + 3))

    def test_beside_the_boxes_a_story_takes_two_lines(self):
        rows = self.draw("right")
        r, c = self.at(rows, "Expired driver's")
        self.assertEqual(c, 12)
        self.assertIn("ministry says", rows[r + 1])
        self.assertEqual(rows[r + 1][2:12].strip(), "")     # no number
        self.assertRegex(rows[r + 2], r"^│ +2 ")            # the next story
        rows = self.draw("top")                              # one line
        r, _ = self.at(rows, "Expired driver's")
        self.assertRegex(rows[r + 1], r"^│ +2 ")

    def test_eighty_columns(self):
        for pos in ("right", "left"):
            rows = self.draw(pos, rows=31, cols=80)
            self.assertTrue(all(len(x.rstrip()) <= 80 for x in rows), pos)
            text = "\n".join(rows)
            self.assertIn("WORLD CLOCKS", text)               # below markets
            self.assertGreater(self.at(rows, "WORLD CLOCKS")[0],
                               self.at(rows, "MARKETS")[0])
            self.assertIn("+1.89%", text)                     # narrow markets
            self.assertNotIn("+4.61", text)
            r, _ = self.at(rows, "Expired driver's")
            self.assertIn("improper...", rows[r + 1])   # cut short
            self.assertRegex(rows[r + 1], r"│    licences")  # under the source
        rows = self.draw("right", rows=24, cols=80)
        self.assertNotIn("WORLD CLOCKS", "\n".join(rows))      # no room

    def test_wrap_lines(self):
        from snahost.newsapp import wrap_lines
        self.assertEqual(wrap_lines("a b c d e f", 3, 3, 9),
                         ["a b", "c d", "e f"])
        self.assertEqual(wrap_lines("a b c d e f g h", 3, 5, 2),
                         ["a b", "c..."])
        self.assertEqual(wrap_lines("", 5, 5, 3), [])

    def test_a_long_post_gets_more_lines(self):
        import dataclasses
        from types import SimpleNamespace as NS
        long = " ".join("word%d" % i for i in range(60))   # ~410 characters
        svc = service(social=SOCIAL, display=quick(crawl_cps=0))
        svc.social.data = [dataclasses.replace(p, summary=long)
                           for p in svc.social.data]
        port = NS(name="TN1", host=None, clock=lambda: 5.0,
                  screen_size=(41, 132), alt_screen=True, caps=None)
        app = NewsApp("NEWS", port, svc, wall=lambda: 1795955400.0)
        app._layout(41, 132, True)
        app.orbit_i = 1                             # the boxes at the right
        pages = app._page_list()
        app.page = next(k for k, p in enumerate(pages) if p[2] == "post")
        rows = app._draw().vt.text().split("\n")
        r, _ = self.at(rows, "word0 ")
        self.assertIn("word1 ", rows[r])
        for k in range(1, 5):                       # five more lines
            self.assertRegex(rows[r + k], r"^│ {11}word")
        self.assertTrue(rows[r + 5][:132 - 46].rstrip(" │").endswith("..."))
        self.assertRegex(rows[r + 6], r"^│ +\d+ MASTO")       # the next one
        # six lines each: five posts fit in the pane's 35 rows
        self.assertEqual([p[1] for p in pages if p[2] == "post"], [4])
        app.service.social.data = svc.social.data * 2
        self.assertEqual([p[1] for p in app._page_list() if p[2] == "post"],
                         [5, 3])

    def test_two_lines(self):
        from snahost.newsapp import two_lines
        self.assertEqual(two_lines("short", 10, 10), ("short", ""))
        self.assertEqual(two_lines("one two three four", 9, 20),
                         ("one two", "three four"))
        self.assertEqual(two_lines("one two three four", 9, 8),
                         ("one two", "three..."))
        self.assertEqual(two_lines("abcdefghijkl", 5, 20), ("abcde", "fghijkl"))


def quick(**kw):
    d = dict(newsfeed.DEFAULTS["display"], dash_secs=2, clock_secs=2,
             type_cps=200, page_hold=1, saver_minutes=0)
    d.update(kw)
    return d


class LiveScreenTests(ScreenTests):
    """LIVE mode's moving parts: the crawl, the rotation, the wire, the
    screen saver, and the pacing of frames."""

    def live_rig(self, **display):
        svc = service(display=quick(**display))
        while svc.fetch_article():
            pass
        rig = self.connect(svc)
        app = self.app(rig)
        app.rng.seed(1)
        return rig, app

    def test_the_headlines_crawl(self):
        rig, app = self.live_rig(dash_secs=60)
        row1 = rig.pc.screens[-1].split("\n")[1]
        rig.advance(1.0)
        later = rig.pc.screens[-1].split("\n")[1]
        self.assertNotEqual(row1, later)
        self.assertIn(":", later)                   # SOURCE: title
        self.assertEqual(rig.pc.violations, [])

    def test_rotation_types_a_story_then_shows_the_clock(self):
        rig, app = self.live_rig(rotation=["dash", "wire", "clock"])
        self.assertEqual(app.scene, "dash")
        seen = []
        for _ in range(200):
            rig.advance(0.25)
            seen.append((app.scene, rig.pc.screens[-1]))
            if app.scene == "clock":
                break
        scenes = [sc for sc, _ in seen]
        self.assertIn("wire", scenes)
        self.assertEqual(scenes[-1], "clock")
        wire = [scr for sc, scr in seen if sc == "wire"]
        self.assertIn("WIRE:", wire[0])
        # typed out a little at a time: the text grows
        lengths = [len(scr.replace(" ", "")) for scr in wire]
        self.assertLess(lengths[0], max(lengths))
        clock = seen[-1][1]
        self.assertIn(time.strftime("%B", time.localtime(app.wall()))
                      .upper(), clock)              # the date under it
        self.assertIn("POUGHKEEPSIE NY", clock)     # and the weather
        self.assertIn("LIVE", rig.pc.screens[-1])
        self.assertTrue(rig.pc.host_may_send)
        self.assertEqual(rig.pc.violations, [])

    def test_headlines_only_never_types_a_story(self):
        display = newsfeed.headlines_only({"display": quick(
            rotation=["dash", "wire", "clock"])})["display"]
        rig, app = self.live_rig(**display)
        scenes = set()
        for _ in range(200):
            rig.advance(0.25)
            scenes.add(app.scene)
        self.assertEqual(scenes, {"dash", "clock"})
        self.assertEqual(rig.pc.violations, [])
        for rot in (["wire"], [], None):            # nothing else left
            cfg = newsfeed.headlines_only({"display": {"rotation": rot}})
            self.assertEqual(cfg["display"]["rotation"], ["dash"])

    def test_the_wire_prefers_full_stories(self):
        rig, app = self.live_rig(rotation=["wire"])
        app.recent = []
        app._start_scene("wire", app._now())
        self.assertTrue(app.wire["story"].link.endswith("/1"))
        rig.advance(3.0)
        self.assertIn("The council met", rig.pc.screens[-1])

    def test_attn_on_the_wire_opens_that_story(self):
        rig, app = self.live_rig(rotation=["wire"])
        app.recent = []
        app._start_scene("wire", app._now())
        n = app.wire["index"] + 1
        rig.advance(0.5)
        self.attn(rig)
        self.assertFalse(rig.pc.host_may_send)
        self.assertIn("STORY %d OF" % n, rig.pc.screens[-1])
        self.assertIn("PAGE 1/", rig.pc.screens[-1])
        rig.pc.press(0xC8)                          # PF20: next page
        rig.pump()
        self.assertIn("PAGE 2/", rig.pc.screens[-1])
        rig.pc.press(0xC7)                          # PF19: back
        rig.pump()
        self.assertIn("PAGE 1/", rig.pc.screens[-1])
        self.assertEqual(rig.pc.violations, [])

    def test_posts_take_turns_with_the_headlines(self):
        svc = service(social=SOCIAL,
                      display=quick(rotation=["dash"], dash_secs=2))
        rig = self.connect(svc)
        app = self.app(rig)
        n = len(svc.news.data)
        screens = []
        for _ in range(4):
            rig.advance(2.25)
            screens.append(rig.pc.screens[-1])
        posts, news = screens[0], screens[1]
        self.assertIn("POSTS: @news.example @desk", posts)
        self.assertNotIn("@desk@", posts)                 # short on the pane
        self.assertRegex(posts, r"%d BSKY +@news\.example  Launch "
                         % (n + 1))
        self.assertIn("moved to Friday Weather at the pad.", posts)
        self.assertIn("MASTO", posts)
        self.assertIn("HEADLINES", news)
        self.assertNotIn("POSTS:", news)
        self.assertIn("POSTS:", screens[2])
        # with the keyboard: a post by its number
        self.attn(rig)
        rig.pc.type_enter(str(n + 1), field_addr=INPUT)
        rig.pump()
        story = rig.pc.screens[-1]
        self.assertIn("POST %d OF %d: BSKY" % (n + 1, n + 4), story)
        self.assertIn("Weather at the pad.", story)
        self.assertIn("bsky.app/profile/news.example/post/3abc", story)
        self.assertEqual(svc.article_queue.count(
            "https://bsky.app/profile/news.example/post/3abc"), 0)
        self.assertEqual(rig.pc.violations, [])

    def test_screen_saver_and_waking_it(self):
        rig, app = self.live_rig(saver_minutes=0.01, saver_move=1,
                                 orbit=False)
        rig.advance(1.0)
        self.assertEqual(app.scene, "saver")
        screen = rig.pc.screens[-1]
        self.assertNotIn(TITLE, screen)
        self.assertNotIn("===>", screen)
        self.assertNotIn("LIVE", screen)
        self.assertIn("POUGHKEEPSIE NY", screen)
        lit = [i for i, line in enumerate(screen.split("\n")) if line.strip()]
        moved = False
        for _ in range(10):
            rig.advance(1.0)
            now = [i for i, line in enumerate(rig.pc.screens[-1].split("\n"))
                   if line.strip()]
            moved = moved or now != lit
        self.assertTrue(moved)
        self.attn(rig)                               # wakes, still LIVE
        self.assertEqual(app.scene, "dash")
        rig.advance(0.5)
        self.assertIn(TITLE, rig.pc.screens[-1])
        self.assertTrue(rig.pc.host_may_send)
        self.assertEqual(rig.pc.violations, [])

    def test_no_screen_saver_while_the_boxes_go_round(self):
        rig, app = self.live_rig(saver_minutes=0.01, saver_move=1)
        for _ in range(5):
            rig.advance(1.0)
            self.assertNotEqual(app.scene, "saver")
        self.assertIn(TITLE, rig.pc.screens[-1])

    def test_the_boxes_go_round_each_time_the_dashboard_comes_back(self):
        rig, app = self.live_rig(rotation=["dash"], dash_secs=2)
        self.assertEqual(app.orbit_i, 0)
        seen = []
        for _ in range(4):
            rig.advance(2.25)
            lines = rig.pc.screens[-1].split("\n")
            seen.append((app.orbit_i, lines))
        self.assertEqual([i for i, _ in seen], [1, 2, 3, 0])
        right, bottom, left, top = (lines for _, lines in seen)
        self.assertIn("HEADLINES", right[2][:20])
        self.assertIn("WEATHER", right[2][40:])
        self.assertIn(TITLE, bottom[21])               # title at the bottom
        self.assertRegex(bottom[20], r"[A-Z]+: ")      # the crawl above it
        self.assertIn("HEADLINES", bottom[0])
        self.assertTrue(bottom[22].rstrip().endswith("Attn to use the "
                                                     "keyboard."))
        self.assertTrue(bottom[22].startswith("   "))  # status to the right
        self.assertIn("WEATHER", left[0][:20])
        self.assertIn(TITLE, top[0])
        self.assertTrue(top[22].startswith(" LIVE"))
        self.assertEqual(rig.pc.violations, [])

    def test_attn_brings_the_boxes_back_to_the_top(self):
        rig, app = self.live_rig(rotation=["dash"], dash_secs=2)
        rig.advance(4.5)
        self.assertEqual(app.orbit_i, 2)
        self.attn(rig)
        lines = rig.pc.screens[-1].split("\n")
        self.assertIn(TITLE, lines[0])
        self.assertIn("WEATHER", lines[2])
        rig.pc.press(0xC1)                          # PF13: LIVE, from the top
        rig.pump()
        self.assertEqual(app.orbit_i, 0)

    def test_orbit_off(self):
        rig, app = self.live_rig(rotation=["dash"], dash_secs=2, orbit=False)
        rig.advance(4.5)
        self.assertEqual(app.orbit_i, 0)
        self.assertIn("WEATHER", rig.pc.screens[-1].split("\n")[2])

    def test_frames_wait_for_their_response(self):
        rig, app = self.live_rig(dash_secs=60)
        eri = []
        on_data = rig.pc._on_data

        def spy(data):
            rh = RH.decode(data[6:9])
            if not rh.response and rh.cat == sna.CAT_FMD and rh.eci:
                eri.append(rh.eri)
            on_data(data)
        rig.pc.link.on_data = spy
        rig.advance(1.0)
        self.assertIn(False, eri)                   # definite response asked
        self.assertFalse(app.inflight)              # and it came back
        app.inflight, app.inflight_at = True, app._now()
        n = len(rig.pc.raw_streams)
        rig.advance(2.0)
        self.assertEqual(len(rig.pc.raw_streams), n)   # held back
        rig.advance(9.0)                            # no response: carry on
        self.assertGreater(len(rig.pc.raw_streams), n)

    def test_a_slow_terminal_gets_time_to_itself(self):
        rig, app = self.live_rig(dash_secs=60)
        rig.advance(1.0)
        # a frame the terminal took 0.8 s to answer (a 386 drawing it)
        now = app._now()
        app.inflight, app.inflight_at = True, now - 0.8
        app._frame_done()
        self.assertAlmostEqual(app.next_frame, now + 0.8)
        n = len(rig.pc.raw_streams)
        rig.advance(0.6)
        self.assertEqual(len(rig.pc.raw_streams), n)   # resting
        rig.advance(0.5)
        self.assertGreater(len(rig.pc.raw_streams), n)
        # a quick answer leaves the usual frame rate alone
        now = app._now()
        app.next_frame = now + 0.25
        app.inflight, app.inflight_at = True, now - 0.01
        app._frame_done()
        self.assertAlmostEqual(app.next_frame, now + 0.25)


if __name__ == "__main__":
    unittest.main()
