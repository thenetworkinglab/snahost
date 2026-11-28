# SPDX-License-Identifier: GPL-3.0-or-later
"""The NEWS application: feed parsing, the background service (with fake
fetches; nothing here touches the internet) and the 3270 screens on the
simulated PS/2.  Run:  python3 -m unittest -v"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from snahost import ds3270, llc, newsfeed, sna, termapp       # noqa: E402
from snahost.host import Config                               # noqa: E402
from snahost.newsapp import TITLE, NewsApp, spark             # noqa: E402
from snahost.sna import PIU, RH, TH                           # noqa: E402
from test_loopback import SAMPLE_QUERY_REPLY, Rig             # noqa: E402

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
              "temperature_2m_min": [6.3, 5.0, 2.1]}}).encode()


def quote_json(price, closes):
    return json.dumps({"chart": {"result": [{
        "meta": {"regularMarketPrice": price, "currency": "USD"},
        "indicators": {"quote": [{"close": closes}]}}]}}).encode()


def fake_fetch(fail=()):
    def fetch(url):
        for bad in fail:
            if bad in url:
                raise OSError("unreachable")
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
    for kind in ("weather", "markets", "news"):
        s.refresh(kind)
    return s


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
        self.assertEqual(s.version, 3)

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
        self.assertLess(len(rig.pc.raw_streams[-1]), 200)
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


if __name__ == "__main__":
    unittest.main()
