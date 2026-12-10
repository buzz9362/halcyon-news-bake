"""Dec 9 2026 (cast): the cast snapshot builder (cast/cast_snapshot.py).

Run from the repo root:  python -m pytest tests/test_cast_snapshot.py -q
No network and no R2: feeds come from in-memory fixtures and files go to a temp dir.
Every rejecting test has its accepting control next to it.
"""
import copy
import hashlib
import importlib.util
import json
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load():
    path = os.path.join(ROOT, "cast", "cast_snapshot.py")
    spec = importlib.util.spec_from_file_location("cast_snapshot_t", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cs = _load()
NOW = cs.parse_date_ms("Wed, 09 Dec 2026 00:00:00 GMT")


def feed(items: str, channel_explicit: str = "false") -> bytes:
    return ("""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel>
<title>T</title><itunes:explicit>%s</itunes:explicit>%s</channel></rss>""" % (channel_explicit, items)).encode("utf-8")


def item(title="Episode title", url="https://cdn.example.com/a.mp3", typ="audio/mpeg", pub="Tue, 08 Dec 2026 10:00:00 +0000",
         dur="", guid="", desc="", explicit=""):
    x = "<item><title><![CDATA[%s]]></title><description><![CDATA[%s]]></description>" % (title, desc)
    if guid:
        x += "<guid>%s</guid>" % guid
    if pub:
        x += "<pubDate>%s</pubDate>" % pub
    if dur:
        x += "<itunes:duration>%s</itunes:duration>" % dur
    if explicit:
        x += "<itunes:explicit>%s</itunes:explicit>" % explicit
    if url is not None:
        x += '<enclosure url="%s" type="%s" length="1"/>' % (url, typ)
    return x + "</item>"


def eps_of(data: bytes, n=20):
    return cs.episodes_from_feed(cs.parse_feed(data), n, NOW)


def roster(ids=("aa", "bb", "cc")):
    return {"schema": 1, "app": "t-app", "topic": "kpop", "langs": {"en": list(ids), "es": list(ids)},
            "shows": [{"id": i, "title": "Show " + i, "publisher": "Pub", "lang": "en", "feedUrl": "https://example.com/%s.xml" % i,
                       "link": "", "artUrl": "https://img.example.com/%s.jpg" % i, "tier": 1, "topicNote": "k", "verified": "2026-12-09",
                       "addedBy": "harvest"} for i in ids]}


class Parsing(unittest.TestCase):
    def test_durations(self):
        self.assertEqual(cs.parse_duration("1:02:03"), 3723)
        self.assertEqual(cs.parse_duration("45:30"), 2730)
        self.assertEqual(cs.parse_duration("3600"), 3600)
        self.assertEqual(cs.parse_duration("1234.7"), 1234)
        for bad in ("", None, "abc", "-5", "1:2:3:4", "999999"):
            self.assertEqual(cs.parse_duration(bad), 0, bad)

    def test_dates(self):
        a = cs.parse_date_ms("Tue, 08 Dec 2026 10:00:00 +0000")
        self.assertEqual(cs.parse_date_ms("Tue, 08 Dec 2026 10:00:00 GMT"), a)
        self.assertEqual(cs.parse_date_ms("Tue, 08 Dec 2026 02:00:00 PST"), a)
        self.assertEqual(cs.parse_date_ms("2026-12-08T10:00:00Z"), a)
        self.assertEqual(cs.parse_date_ms("2026-12-08T11:00:00+01:00"), a)
        self.assertEqual(cs.parse_date_ms("2026-12-08"), cs.parse_date_ms("Tue, 08 Dec 2026 00:00:00 +0000"))
        self.assertEqual(cs.parse_date_ms("not a date"), 0)

    def test_http_upgrade_and_unfixable(self):
        e = eps_of(feed(item(url="http://cdn.example.com/x.mp3")))
        self.assertEqual(e[0]["u"], "https://cdn.example.com/x.mp3")
        self.assertEqual(eps_of(feed(item(url="ftp://cdn.example.com/x.mp3"))), [])
        self.assertEqual(eps_of(feed(item(url="https://cdn.example.com/a b.mp3"))), [])

    def test_video_only_skipped(self):
        self.assertEqual(eps_of(feed(item(url="https://cdn.example.com/v.mp4", typ="video/mp4"))), [])
        self.assertEqual(len(eps_of(feed(item(url="https://cdn.example.com/v.m4a", typ="audio/x-m4a")))), 1)  # control
        # untyped enclosure counts only with an audio extension
        self.assertEqual(len(eps_of(feed(item(url="https://cdn.example.com/a.mp3?x=1", typ="")))), 1)
        self.assertEqual(eps_of(feed(item(url="https://cdn.example.com/page", typ=""))), [])
        self.assertEqual(eps_of(feed(item(url=None))), [])

    def test_explicit_item_kept_and_marked(self):
        # owner ruling Dec 10: explicit items stay, marked with "explicit": true; the key is absent when false
        u = "https://c.example/%d.mp3"
        e = eps_of(feed(item(title="Clean one", guid="1", url=u % 1) + item(title="Rude one", guid="2", url=u % 2, explicit="yes")
                        + item(title="Rude two", guid="3", url=u % 3, explicit="true")
                        + item(title="Clean two", guid="4", url=u % 4, explicit="no")))
        self.assertEqual([x["t"] for x in e], ["Clean one", "Rude one", "Rude two", "Clean two"])
        self.assertEqual([x.get("explicit") for x in e], [None, True, True, None])
        self.assertNotIn("explicit", e[0])

    def test_channel_explicit_show_kept_and_marked(self):
        r = roster(("aa", "bb"))
        data = {"https://example.com/aa.xml": feed(item(), "yes"), "https://example.com/bb.xml": feed(item())}
        shows, _, explicit = cs.collect(r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)
        self.assertEqual(explicit, {"aa"})
        self.assertEqual(set(shows), {"aa", "bb"})
        self.assertIs(shows["aa"]["explicit"], True)
        self.assertNotIn("explicit", shows["bb"])
        self.assertEqual(cs.gate(cs.snapshot_for(r, "en", shows, NOW), r, "en"), [])

    def test_newest_first_and_cap(self):
        items = "".join(item(title="Ep %02d" % d, guid=str(d), url="https://c.example/%d.mp3" % d,
                             pub="%02d Nov 2026 10:00:00 GMT" % d) for d in (3, 25, 1, 14, 9))
        e = eps_of(feed(items), n=3)
        self.assertEqual([x["t"] for x in e], ["Ep 25", "Ep 14", "Ep 09"])

    def test_guid_fallback_and_dedupe(self):
        e = eps_of(feed(item(guid="") + item(guid="")))
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0]["g"], "https://cdn.example.com/a.mp3")

    def test_future_dated_item_skipped(self):
        self.assertEqual(eps_of(feed(item(pub="Fri, 01 Jan 2027 00:00:00 GMT"))), [])

    def test_non_latin_title(self):
        e = eps_of(feed(item(title="EP.10 閃亮的 | Plave 「플레이브」 Talk")))
        self.assertEqual(e[0]["t"], "EP.10 | Plave Talk")
        self.assertEqual(cs.non_latin_letters(e[0]["t"]), [])
        # a title that is left under 4 characters is dropped
        self.assertEqual(eps_of(feed(item(title="방탄소년단 EP"))), [])
        # Latin diacritics, ordinals and emoji stay
        self.assertEqual(cs.latin_only("Corazón y K-pop 1ª parte \U0001F49C"), "Corazón y K-pop 1ª parte \U0001F49C")
        # fullwidth ASCII becomes plain ASCII
        self.assertEqual(cs.latin_only("Ｋ－ＰＯＰ news"), "K-POP news")

    def test_html_entities_control_chars(self):
        e = eps_of(feed(item(title="Tom &amp;amp; Jerry\x07", desc="<p>Hello&nbsp;<b>world</b></p>\n\n<br/>again")))
        self.assertEqual(e[0]["t"], "Tom & Jerry")
        self.assertEqual(e[0]["d"], "Hello world again")

    def test_pii_scrub(self):
        d = cs.clean_desc("Write to fan.mail@example.com or call +1 (555) 123-4567, follow @kpop_fan_99 and "
                          "@ PermissionToStanPodcast, see https://x.example/p?a=1 and patreon.com/show. Aired 2026.12.08.")
        self.assertEqual(cs.pii_hits(d), [], d)
        self.assertIn("2026.12.08", d)  # a date is not a phone number
        for leak in ("example.com", "555", "kpop_fan", "PermissionToStan", "patreon", "https"):
            self.assertNotIn(leak, d)
        self.assertEqual(cs.clean_desc("BTS @ Coachella was great"), "BTS @ Coachella was great")  # control

    def test_description_clip(self):
        d = cs.clean_desc("word " * 100)
        self.assertLessEqual(len(d), 180)
        self.assertTrue(d.endswith("word…"), d)

    def test_broken_xml_fallback(self):
        data = feed(item(title="Good one", guid="1") + item(title="Good two", guid="2", url="https://c.example/2.mp3"))
        broken = data.replace(b"<title>T</title>", b"<title>T &nbsp; broken</title>")
        e = eps_of(broken)
        self.assertEqual(cs.parse_feed(broken)["parser"], "rx")
        self.assertEqual([x["t"] for x in e], ["Good one", "Good two"])
        # truncated mid-item keeps the complete items
        cut = data[: data.index(b"Good two") + 4]
        self.assertEqual([x["t"] for x in eps_of(cut)], ["Good one"])


def chan(desc_xml: str) -> bytes:
    return ("""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel>
<title>T</title>%s%s</channel></rss>""" % (desc_xml, item())).encode("utf-8")


def show_desc(data: bytes) -> str:
    return cs.clean_show_desc(cs.parse_feed(data)["desc"])


class ShowDesc(unittest.TestCase):
    LONG = "A weekly K-pop talk show about comebacks, tours and fandom news."

    def test_from_description(self):
        d = show_desc(chan("<description><![CDATA[<p>%s</p>]]></description>"
                           "<itunes:summary>Summary text that should lose to description</itunes:summary>" % self.LONG))
        self.assertEqual(d, self.LONG)

    def test_fallback_to_summary_then_subtitle(self):
        self.assertEqual(show_desc(chan("<itunes:summary>%s</itunes:summary>" % self.LONG)), self.LONG)
        self.assertEqual(show_desc(chan("<itunes:subtitle>%s</itunes:subtitle>" % self.LONG)), self.LONG)
        # the broken-XML path reads the same fields
        broken = chan("<itunes:summary>%s &nbsp;</itunes:summary>" % self.LONG)
        self.assertEqual(cs.parse_feed(broken)["parser"], "rx")
        self.assertEqual(show_desc(broken), self.LONG)

    def test_clip_at_300(self):
        d = show_desc(chan("<description>%s</description>" % ("talk " * 120)))
        self.assertLessEqual(len(d), 300)
        self.assertGreater(len(d), 250)
        self.assertTrue(d.endswith("talk…"), d)

    def test_pii_removed(self):
        d = show_desc(chan("<description>%s Mail us at fans@example.com. Call +1 555 123 4567 or follow @kpop_pod "
                           "and visit https://pod.example/x</description>" % self.LONG))
        self.assertEqual(cs.pii_hits(d), [])
        self.assertEqual(d, self.LONG)  # the dangling sentences go too

    def test_missing_or_thin_is_empty(self):
        self.assertEqual(show_desc(chan("")), "")
        self.assertEqual(show_desc(chan("<description>K-pop!</description>")), "")  # under 20 chars
        self.assertEqual(show_desc(chan("<description>방탄소년단 팟캐스트</description>")), "")

    def test_roster_override_wins_and_carry_keeps_desc(self):
        r = roster(("aa", "bb"))
        r["shows"][0]["desc"] = "Editor-written description for show aa."
        data = {s["feedUrl"]: chan("<description>%s</description>" % self.LONG) for s in r["shows"]}
        shows, state, _ = cs.collect(r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)
        self.assertEqual(shows["aa"]["desc"], "Editor-written description for show aa.")
        self.assertEqual(shows["bb"]["desc"], self.LONG)

        def down(u):
            raise IOError("HTTP 503")
        carried, _, _ = cs.collect(r, 20, NOW + 3600_000, fetcher=down, prev_shows=shows, state=state, log=lambda *_: None)
        self.assertEqual(carried["bb"]["desc"], self.LONG)

    def test_dangling_phrase_trim(self):
        self.assertEqual(cs.clean_desc("New BTS episode out now. Follow us on https://x.example/p"), "New BTS episode out now.")
        self.assertEqual(cs.clean_desc("New BTS episode out now. Email: a@b.com. More next week!"),
                         "New BTS episode out now. More next week!")
        # control: a token in the middle of a sentence leaves the sentence
        self.assertEqual(cs.clean_desc("We met @idol at KCON and it was great."), "We met at KCON and it was great.")
        # removed tokens do not leave ", ," or a space before a comma
        self.assertEqual(cs.clean_desc("On YouTube, player.fm, Podbean and Deezer."), "On YouTube, Podbean and Deezer.")
        self.assertEqual(cs.clean_desc("Daebak (대박), a Korean word."), "Daebak, a Korean word.")
        # never cut under 20 chars: only the token goes
        self.assertEqual(cs.clean_desc("Short one. Mail us at a@b.com"), "Short one. Mail us at")


class Dashes(unittest.TestCase):
    EM, EN, BAR = "\u2014", "\u2013", "\u2015"

    def test_word_dash_word(self):
        self.assertEqual(cs.clean_desc("BTS %s live in Seoul" % self.EM), "BTS, live in Seoul")
        self.assertEqual(cs.clean_desc("BTS%slive" % self.EN), "BTS, live")
        self.assertEqual(cs.clean_title("#51 %s Sentimentos normais" % self.EM), "#51, Sentimentos normais")

    def test_digit_range(self):
        self.assertEqual(cs.clean_desc("Tours 2019%s2021 and 2022 %s 2024" % (self.EN, self.EM)), "Tours 2019-2021 and 2022-2024")

    def test_leading_and_trailing(self):
        self.assertEqual(cs.clean_title("%s Episode one" % self.EM), "Episode one")
        self.assertEqual(cs.clean_title("Episode one %s" % self.BAR), "Episode one")

    def test_double_dash_and_punctuation(self):
        self.assertEqual(cs.clean_desc("Wait %s%s what? %s %s yes" % (self.EM, self.EM, self.EN, self.EM)), "Wait, what? yes")  # a dash after "?" adds nothing
        self.assertEqual(cs.clean_desc("Ends here %s." % self.EM), "Ends here.")
        self.assertEqual(cs.clean_desc("(%s aside) and more" % self.EM), "(aside) and more")
        for s in ("A %s , B" % self.EM, "A , %s B" % self.EM):
            self.assertNotIn(", ,", cs.clean_desc(s))
            self.assertNotIn(" ,", cs.clean_desc(s))

    def test_dash_after_punctuation(self):
        self.assertEqual(cs.clean_desc("Wait: %s yes" % self.EM), "Wait: yes")
        self.assertEqual(cs.clean_desc("Done. %s Next part" % self.BAR), "Done. Next part")

    def test_control_plain_hyphen_kept(self):
        self.assertEqual(cs.clean_title("K-POP Connection - 2026.12.08"), "K-POP Connection - 2026.12.08")

    def test_show_fields_and_gate(self):
        r = roster(("aa", "bb"))
        r["shows"][0]["title"] = "Show %s aa" % self.EM
        self.assertTrue(cs.validate_roster(r))  # the roster guard refuses it
        data = {s["feedUrl"]: feed(item(title="Ep %s one" % self.EM, desc="Talk %s more" % self.EN)) for s in r["shows"]}
        shows, _, _ = cs.collect(r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)
        snap = cs.snapshot_for(r, "en", shows, NOW)
        self.assertEqual(shows["aa"]["title"], "Show, aa")
        self.assertEqual(sum(cs.to_bytes(snap).decode("utf-8").count(c) for c in cs.DASHES), 0)
        bad = copy.deepcopy(snap); bad["shows"][0]["episodes"][0]["t"] = "Ep %s one" % self.EM
        self.assertTrue(cs.gate(bad, r, "en"))
        bad = copy.deepcopy(snap); bad["shows"][0]["publisher"] = "Pub %s" % self.BAR
        self.assertTrue(cs.gate(bad, r, "en"))


class Gates(unittest.TestCase):
    def setUp(self):
        self.r = roster()
        data = {s["feedUrl"]: feed(item(title="Ep of " + s["id"], desc="talk")) for s in self.r["shows"]}
        self.shows, _, _ = cs.collect(self.r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)
        self.good = cs.snapshot_for(self.r, "en", self.shows, NOW)

    def bad(self, fn):
        b = copy.deepcopy(self.good)
        fn(b)
        return cs.gate(b, self.r, "en")

    def test_good_passes(self):
        self.assertEqual(cs.gate(self.good, self.r, "en"), [])

    def test_each_gate_rejects(self):
        cases = {
            "http audio": lambda b: b["shows"][0]["episodes"][0].update(u="http://x/a.mp3"),
            "http feed": lambda b: b["shows"][0].update(feedUrl="http://x/f.xml"),
            "http art": lambda b: b["shows"][0].update(artUrl="http://x/a.jpg"),
            "explicit ep not bool": lambda b: b["shows"][0]["episodes"][0].update(explicit="yes"),
            "explicit ep false": lambda b: b["shows"][0]["episodes"][0].update(explicit=False),
            "explicit show 1": lambda b: b["shows"][0].update(explicit=1),
            "explicit show false": lambda b: b["shows"][0].update(explicit=False),
            "dup id": lambda b: b["shows"][1].update(id="aa"),
            "unknown id": lambda b: b["shows"][1].update(id="zz"),
            "too few shows": lambda b: b.update(shows=b["shows"][:1]),
            "empty show": lambda b: b["shows"][0].update(episodes=[]),
            "pii email": lambda b: b["shows"][0]["episodes"][0].update(d="mail me at x@y.com"),
            "pii phone": lambda b: b["shows"][0]["episodes"][0].update(d="call 555 123 4567 now"),
            "pii handle": lambda b: b["shows"][0]["episodes"][0].update(t="Talk with @someone"),
            "pii url": lambda b: b["shows"][0]["episodes"][0].update(d="see https://x.example"),
            "non-latin t": lambda b: b["shows"][0]["episodes"][0].update(t="Episode 新"),
            "non-latin publisher": lambda b: b["shows"][0].update(publisher="БТС"),
            "nan": lambda b: b["shows"][0]["episodes"][0].update(s=float("nan")),
            "extra key": lambda b: b["shows"][0].update(blurb="x"),
            "missing desc": lambda b: b["shows"][0].pop("desc"),
            "desc not str": lambda b: b["shows"][0].update(desc=None),
            "desc too long": lambda b: b["shows"][0].update(desc="x" * 301),
            "desc pii": lambda b: b["shows"][0].update(desc="Visit https://x.example today for more"),
            "desc non-latin": lambda b: b["shows"][0].update(desc="Weekly 新 talk about idols"),
            "le mismatch": lambda b: b["shows"][0].update(le=1),
        }
        for name, fn in cases.items():
            self.assertTrue(self.bad(fn), name)

    def test_explicit_true_passes_and_disabled_rejects(self):
        ok = copy.deepcopy(self.good)
        ok["shows"][0]["explicit"] = True
        ok["shows"][1]["episodes"][0]["explicit"] = True
        self.assertEqual(cs.gate(ok, self.r, "en"), [])
        self.assertTrue(cs.gate(self.good, self.r, "en", disabled={"aa"}))

    def test_file_size_ceiling(self):
        big = copy.deepcopy(self.good)
        big["shows"][0]["episodes"][0]["g"] = "g" * (cs.MAX_FILE_BYTES + 1)
        self.assertTrue(any("over" in e for e in cs.gate(big, self.r, "en")))
        self.assertEqual(cs.gate(self.good, self.r, "en"), [])  # control

    def test_sixty_percent_counts_enabled_shows(self):
        two = copy.deepcopy(self.good); two["shows"] = two["shows"][:2]
        self.assertEqual(cs.gate(two, self.r, "en"), [])          # 2 of 3 >= 60 percent
        one = copy.deepcopy(self.good); one["shows"] = one["shows"][:1]
        self.assertTrue(cs.gate(one, self.r, "en"))               # 1 of 3 < 60 percent

    def test_selftest_passes(self):
        self.assertEqual(cs.selftest(), 0)


class Tiers(unittest.TestCase):
    """Owner ruling Dec 10: the first `top` shows of a language file carry up to 20 episodes, the rest 10."""

    def setUp(self):
        ids = tuple("s%d" % i for i in range(5))
        self.r = roster(ids)
        many = "".join(item(title="Ep %02d" % d, guid=str(d), url="https://c.example/%d.mp3" % d,
                            pub="%02d Nov 2026 10:00:00 GMT" % d) for d in range(1, 26))
        data = {s["feedUrl"]: feed(many) for s in self.r["shows"]}
        self.shows, _, _ = cs.collect(self.r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)

    def test_caps_follow_position(self):
        snap = cs.snapshot_for(self.r, "en", self.shows, NOW, 20, 10, 2)
        self.assertEqual([len(s["episodes"]) for s in snap["shows"]], [20, 20, 10, 10, 10])
        # trimming keeps the newest episodes and le stays the newest time
        self.assertEqual(snap["shows"][2]["episodes"][0]["t"], "Ep 25")
        self.assertEqual(snap["shows"][2]["le"], snap["shows"][0]["le"])
        self.assertEqual(cs.gate(snap, self.r, "en", max_eps=20, tail_eps=10, top=2), [])
        # a tail show with 20 episodes fails; the same file passes with a wider top (control)
        full = cs.snapshot_for(self.r, "en", self.shows, NOW, 20, 20, 2)
        self.assertTrue(cs.gate(full, self.r, "en", max_eps=20, tail_eps=10, top=2))
        self.assertEqual(cs.gate(full, self.r, "en", max_eps=20, tail_eps=10, top=5), [])

    def test_same_show_differs_by_language(self):
        r = copy.deepcopy(self.r)
        r["langs"]["es"] = ["s4", "s3", "s2", "s1", "s0"]
        en = cs.snapshot_for(r, "en", self.shows, NOW, 20, 10, 2)
        es = cs.snapshot_for(r, "es", self.shows, NOW, 20, 10, 2)
        self.assertEqual(len(en["shows"][0]["episodes"]), 20)   # s0 is first in en
        self.assertEqual(len(es["shows"][4]["episodes"]), 10)   # and last in es
        self.assertEqual(len(self.shows["s0"]["episodes"]), 20)  # the shared copy is not trimmed in place

    def test_cli_flags(self):
        import inspect
        self.assertIn("tail_eps", inspect.signature(cs.run).parameters)
        self.assertEqual((cs.DEFAULT_EPISODES, cs.DEFAULT_TAIL_EPISODES, cs.DEFAULT_TOP), (20, 10, 30))


class RunAndManifest(unittest.TestCase):
    def run_once(self, tmp, fetcher, now=NOW):
        rp = os.path.join(tmp, "r.json")
        with open(rp, "w", encoding="utf-8") as fh:
            json.dump(roster(), fh)
        out = os.path.join(tmp, "out")
        seed = os.path.join(tmp, "seed")
        # cover art: Apple answers nothing, every image check passes (no network in unit tests)
        code = cs.run(rp, out, False, seed, 20, prev_dir=out, fetcher=fetcher, now_ms=now, log=lambda *_: None,
                      apple_get=lambda u: {"results": []}, verifier=lambda u: True, sleep=lambda s: None)
        with open(os.path.join(out, "manifest.json"), encoding="utf-8") as fh:
            return code, out, seed, json.load(fh)

    def test_manifest_shape_and_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, seed, man = self.run_once(tmp, lambda u: feed(item(title="Ep for " + u[-6:])))
            self.assertEqual(code, 0)
            self.assertEqual(set(man), {"schema", "app", "at", "enabled", "minVersionCode", "disabledShows", "files"})
            self.assertEqual(man["minVersionCode"], {"play": 0, "playAaos": 0, "appning": 0})
            self.assertEqual(set(man["files"]), {"en", "es"})
            for lang, f in man["files"].items():
                with open(os.path.join(out, f["path"]), "rb") as fh:
                    body = fh.read()
                self.assertEqual(hashlib.sha256(body).hexdigest(), f["sha256"])
                self.assertEqual(f["path"], "%s.%s.json" % (lang, f["sha256"][:12]))
                self.assertEqual(f["bytes"], len(body))
                self.assertEqual((f["shows"], f["episodes"]), (3, 3))
                with open(os.path.join(seed, lang + ".json"), "rb") as fh:
                    self.assertEqual(fh.read(), body)  # seed = same bytes as the published file

    def test_failed_feed_carries_over_then_drops(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok = lambda u: feed(item(title="Ep for " + u[-6:]))
            self.run_once(tmp, ok)

            def a_down(u):
                if u.endswith("/aa.xml"):
                    raise IOError("HTTP 503")
                return ok(u)
            code, out, _, man = self.run_once(tmp, a_down, NOW + 3600_000)
            with open(os.path.join(out, man["files"]["en"]["path"]), encoding="utf-8") as fh:
                ids = [s["id"] for s in json.load(fh)["shows"]]
            self.assertEqual(ids, ["aa", "bb", "cc"])  # carried
            code, out, _, man = self.run_once(tmp, a_down, NOW + 15 * cs.DAY_MS)
            with open(os.path.join(out, man["files"]["en"]["path"]), encoding="utf-8") as fh:
                ids = [s["id"] for s in json.load(fh)["shows"]]
            self.assertEqual(ids, ["bb", "cc"])  # past 14 days: dropped

    def test_failing_language_keeps_previous_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, out, _, man1 = self.run_once(tmp, lambda u: feed(item(title="Ep for " + u[-6:])))

            def mostly_down(u):
                if not u.endswith("/cc.xml"):
                    return feed(item(title="방탄"))  # only non-Latin titles: no playable episode
                return feed(item(title="Fresh c"))
            code, out, _, man2 = self.run_once(tmp, mostly_down, NOW + 3600_000)
            self.assertEqual(code, 1)
            self.assertEqual(man2["files"]["en"], man1["files"]["en"])
            self.assertTrue(os.path.exists(os.path.join(out, man1["files"]["en"]["path"])))

    def test_retire_after_two_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = cs.LocalStore(tmp)
            store.put("en.aaaaaaaaaaaa.json", b"{}", True)
            store.put("en.bbbbbbbbbbbb.json", b"{}", True)
            state = {}
            cs.retire(store, state, {"en.bbbbbbbbbbbb.json"}, NOW, log=lambda *_: None)
            self.assertIn("en.aaaaaaaaaaaa.json", store.list())
            cs.retire(store, state, {"en.bbbbbbbbbbbb.json"}, NOW + 3 * cs.DAY_MS, log=lambda *_: None)
            self.assertNotIn("en.aaaaaaaaaaaa.json", store.list())
            self.assertIn("en.bbbbbbbbbbbb.json", store.list())


class Roster(unittest.TestCase):
    def test_validate_roster(self):
        self.assertEqual(cs.validate_roster(roster()), [])
        r = roster(); r["shows"][0]["feedUrl"] = "https://news.example.tw/feed"
        self.assertTrue(cs.validate_roster(r))
        r = roster(); r["shows"][0]["topicNote"] = "Hong Kong fans"
        self.assertTrue(cs.validate_roster(r))
        r = roster(); r["langs"]["en"].append("nope")
        self.assertTrue(cs.validate_roster(r))
        r = roster(); r["shows"][0]["id"] = "Bad_ID"
        self.assertTrue(cs.validate_roster(r))
        for k, v in (("tier", 5), ("tier", "1"), ("dormant", False), ("explicit", True)):
            r = roster(); r["shows"][0][k] = v
            self.assertTrue(cs.validate_roster(r), (k, v))
        r = roster(); r["shows"][0].update(tier=4, dormant=True)
        self.assertEqual(cs.validate_roster(r), [])  # control

    APPLE_ART = "https://is1-ssl.mzstatic.com/image/thumb/Podcasts1/v4/a/b/c/x.jpg/600x600bb.jpg"

    def test_apple_art_fields_accepted(self):
        r = roster()
        r["shows"][0].update(appleId=1458858435, artUrlPublisher="https://img.example.com/orig.jpg", artUrl=self.APPLE_ART)
        r["shows"][1].update(appleId=1, artUrlPublisher="")
        self.assertEqual(cs.validate_roster(r), [])

    def test_apple_art_fields_refused(self):
        for k, v in (("appleId", 0), ("appleId", -5), ("appleId", "1458858435"), ("appleId", 1.5), ("appleId", True),
                     ("appleId", None), ("artUrlPublisher", "http://img.example.com/a.jpg"),
                     ("artUrlPublisher", "img.example.com/a.jpg"), ("artUrlPublisher", 12),
                     ("artUrlPublisher", "https://img.example.tw/a.jpg")):
            r = roster(); r["shows"][0][k] = v
            self.assertTrue(cs.validate_roster(r), (k, v))

    def test_snapshot_emits_only_art_url(self):
        r = roster(("aa", "bb"))
        r["shows"][0].update(appleId=1458858435, artUrlPublisher="https://img.example.com/orig.jpg", artUrl=self.APPLE_ART)
        self.assertEqual(cs.validate_roster(r), [])
        data = {s["feedUrl"]: feed(item(title="Ep of " + s["id"], desc="talk")) for s in r["shows"]}
        shows, _, _ = cs.collect(r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)
        snap = cs.snapshot_for(r, "en", shows, NOW)
        self.assertEqual(cs.gate(snap, r, "en"), [])
        a = [s for s in snap["shows"] if s["id"] == "aa"][0]
        self.assertEqual(a["artUrl"], self.APPLE_ART)
        self.assertNotIn("appleId", a)
        self.assertNotIn("artUrlPublisher", a)
        self.assertNotIn("orig.jpg", cs.to_bytes(snap).decode("utf-8"))

    def test_shipped_rosters_are_valid(self):
        d = os.path.join(ROOT, "cast", "rosters")
        names = [n for n in os.listdir(d) if n.endswith(".cast.json")]
        self.assertTrue(names)
        for n in names:
            with open(os.path.join(d, n), encoding="utf-8") as fh:
                self.assertEqual(cs.validate_roster(json.load(fh)), [], n)


class AllowScripts(unittest.TestCase):
    """Dec 10: roster "allowScripts": ["Devanagari"] keeps Devanagari in episode t/d and show desc only."""
    HI = "बॉलीवुड ख़बरें १२। ꣲ᳐"

    def _feeds(self, r):
        return {s["feedUrl"]: feed(item(title="Ep %s %s" % (s["id"], self.HI), desc="Talk %s about films" % self.HI))
                for s in r["shows"]}

    def _snap(self, r):
        shows, _, _ = cs.collect(r, 20, NOW, fetcher=self._feeds(r).__getitem__, log=lambda *_: None)
        return cs.snapshot_for(r, "en", shows, NOW)

    def test_allowed_with_field(self):
        r = roster(); r["allowScripts"] = ["Devanagari"]
        self.assertEqual(cs.validate_roster(r), [])
        snap = self._snap(r)
        e = snap["shows"][0]["episodes"][0]
        self.assertIn(self.HI, e["t"])
        self.assertIn(self.HI, e["d"])
        self.assertEqual(cs.gate(snap, r, "en"), [])
        s = dict(r["shows"][0], desc="A weekly Bollywood show %s with reviews" % self.HI)
        self.assertIn(self.HI, cs.build_show(s, [e], allow=("Devanagari",))["desc"])

    def test_refused_without_field(self):
        r = roster()
        snap = self._snap(r)
        e = snap["shows"][0]["episodes"][0]
        self.assertFalse(cs.non_latin_letters(e["t"]) or cs.non_latin_letters(e["d"]))
        self.assertNotIn("१", e["t"])  # Devanagari digits go too
        self.assertEqual(cs.gate(snap, r, "en"), [])
        # the same Devanagari text injected into a roster without the field is refused by the gate
        ra = copy.deepcopy(r); ra["allowScripts"] = ["Devanagari"]
        dsnap = self._snap(ra)
        self.assertTrue(cs.gate(dsnap, r, "en"))
        bad = copy.deepcopy(snap); bad["shows"][0]["desc"] = "Weekly talk %s show" % self.HI
        self.assertTrue(cs.gate(bad, r, "en"))

    def test_title_and_publisher_still_refused(self):
        r = roster(); r["allowScripts"] = ["Devanagari"]
        snap = self._snap(r)
        for k in ("title", "publisher"):
            bad = copy.deepcopy(snap); bad["shows"][0][k] = "Show " + self.HI
            self.assertTrue([x for x in cs.gate(bad, r, "en") if "non-Latin " + k in x], k)
            r2 = copy.deepcopy(r); r2["shows"][0][k] = "Show " + self.HI
            self.assertTrue([x for x in cs.validate_roster(r2) if "non-Latin letters in " + k in x], k)

    def test_other_scripts_still_refused_with_field(self):
        r = roster(); r["allowScripts"] = ["Devanagari"]
        self.assertEqual(cs.latin_only("Ep 방탄 با", ("Devanagari",)), "Ep")
        bad = copy.deepcopy(self._snap(r)); bad["shows"][0]["episodes"][0]["d"] = "Talk 방탄"
        self.assertTrue(cs.gate(bad, r, "en"))

    def test_bad_field_values_refused(self):
        for v in (["Hangul"], "Devanagari", [], ["Devanagari", 1]):
            r = roster(); r["allowScripts"] = v
            self.assertTrue(cs.validate_roster(r), v)


MZ_OLD = "https://is1-ssl.mzstatic.com/image/thumb/P/v4/o/old.jpg/600x600bb.jpg"
MZ_NEW = "https://is1-ssl.mzstatic.com/image/thumb/P/v4/n/new.jpg/600x600bb.jpg"


class FakeApple:
    """Stands in for the iTunes API: art by id for lookups, results by title for searches."""

    def __init__(self, art=None, search=None, fail=None):
        self.art, self.search, self.fail, self.urls = art or {}, search or {}, fail, []

    def __call__(self, url):
        self.urls.append(url)
        if self.fail:
            raise self.fail
        if "/lookup?" in url:
            ids = [int(x) for x in url.split("id=")[1].split("&")[0].split(",")]
            return {"results": [{"collectionId": i, "artworkUrl600": self.art[i]} for i in ids if i in self.art]}
        return {"results": self.search.get(url, [])}


class Checker:
    def __init__(self, bad=()):
        self.bad, self.calls = set(bad), []

    def __call__(self, url):
        self.calls.append(url)
        return url not in self.bad


def art_roster():
    r = roster(("aa", "bb", "cc"))
    r["shows"][0].update(appleId=101, artUrl=MZ_OLD)
    r["shows"][1].update(appleId=102)
    del r["shows"][2]["artUrl"]  # cc: added by hand, feed only
    return r


def resolve(r, apple, checker, state=None, feed_art=None, prev=None, now=NOW):
    state = {} if state is None else state
    shows = {s["id"]: {} for s in r["shows"]}
    fa = {"aa": "https://cdn.example.com/aa-feed.jpg", "bb": "https://cdn.example.com/bb-feed.jpg",
          "cc": "https://cdn.example.com/cc-feed.jpg"} if feed_art is None else feed_art
    client = cs.AppleClient(apple, sleep=lambda s: None, log=lambda *_: None)
    return cs.resolve_art(r, shows, fa, prev or {}, state, now, client, checker, log=lambda *_: None), state, client


MZ_PLACEHOLDER = ("https://is1-ssl.mzstatic.com/image/thumb/Features/v4/5f/88/96/5f8896e9-9be5-529a-af14-cc807367568a/"
                  "mza_1382744875394257421.png/600x600bb.jpg")


class Placeholder(unittest.TestCase):
    """Dec 10: Apple's generic grey tile passed the HTTP check and showed in the car (hype-id ngobrol-sinema)."""

    def test_url_rule_with_controls(self):
        self.assertTrue(cs.is_placeholder_art(MZ_PLACEHOLDER))
        self.assertTrue(cs.is_placeholder_art(MZ_PLACEHOLDER.replace("600x600bb", "200x200bb")))
        for real in ("https://is1-ssl.mzstatic.com/image/thumb/Podcasts211/v4/c8/38/90/x/a.jpg/600x600bb.jpg",
                     "https://is1-ssl.mzstatic.com/image/thumb/PodcastSource116/v4/e9/da/15/x/f.jpg/600x600bb.jpg",
                     "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/aa/bb/cc/x/c.jpg/600x600bb.jpg",
                     "https://cdn.example.com/Features/cover.jpg",  # not mzstatic: the rule does not apply
                     MZ_OLD):
            self.assertFalse(cs.is_placeholder_art(real), real)

    def test_bytes_rule_with_control(self):
        self.assertTrue(all(len(h) == 64 for h in cs.ART_PLACEHOLDER_SHA256))
        self.assertFalse(cs.is_placeholder_bytes(b"\xff\xd8\xff a real cover"))

    def test_apple_placeholder_falls_back_to_feed(self):
        r = art_roster()
        chk = Checker()
        res, _, _ = resolve(r, FakeApple({101: MZ_PLACEHOLDER, 102: MZ_NEW}), chk)
        self.assertEqual((res["art"]["aa"], res["source"]["aa"]), ("https://cdn.example.com/aa-feed.jpg", "feed"))
        self.assertEqual((res["art"]["bb"], res["source"]["bb"]), (MZ_NEW, "apple"))  # control
        self.assertNotIn(MZ_PLACEHOLDER, chk.calls)  # never even checked

    def test_roster_and_carry_placeholder_skipped(self):
        r = art_roster()
        r["shows"][2]["artUrl"] = MZ_PLACEHOLDER
        prev = {"cc": {"artUrl": MZ_PLACEHOLDER}}
        res, _, _ = resolve(r, FakeApple({}), Checker(), feed_art={}, prev=prev)
        self.assertEqual(res["art"]["cc"], "")  # no real cover left: reported as missing, never the grey tile
        res, _, _ = resolve(r, FakeApple({}), Checker(), feed_art={"cc": "https://cdn.example.com/cc-feed.jpg"}, prev=prev)
        self.assertEqual(res["art"]["cc"], "https://cdn.example.com/cc-feed.jpg")

    def test_cached_placeholder_is_not_reused(self):
        # a state.json written before the rule holds the placeholder as verified: it must not survive
        state = {"art": {"aa": {"url": MZ_PLACEHOLDER, "verifiedAt": NOW - 1000, "source": "apple", "appleId": 101}}}
        res, _, _ = resolve(art_roster(), FakeApple({101: MZ_PLACEHOLDER}), Checker(), state=state)
        self.assertEqual(res["art"]["aa"], "https://cdn.example.com/aa-feed.jpg")


class CoverArt(unittest.TestCase):
    def test_apple_lookup_updates_changed_artwork(self):
        new_raw = MZ_NEW.replace("600x600bb", "100x100bb")
        res, state, client = resolve(art_roster(), FakeApple({101: new_raw}), Checker())
        self.assertEqual(res["art"]["aa"], MZ_NEW)  # normalized to 600x600bb.jpg
        self.assertEqual(res["source"]["aa"], "apple")
        self.assertEqual(state["art"]["aa"]["url"], MZ_NEW)
        self.assertEqual(client.calls["lookup"], 1)
        # bb is no longer listed in Apple: the feed cover takes over
        self.assertEqual((res["art"]["bb"], res["source"]["bb"]), ("https://cdn.example.com/bb-feed.jpg", "feed"))

    def test_lookup_batches_of_100_with_spacing(self):
        ids = tuple("s%d" % i for i in range(205))
        r = roster(ids)
        for n, s in enumerate(r["shows"]):
            s["appleId"] = 1000 + n
        slept = []
        client = cs.AppleClient(FakeApple(), sleep=slept.append, clock=lambda: 0.0, log=lambda *_: None)
        cs.resolve_art(r, {i: {} for i in ids}, {}, {}, {}, NOW, client, Checker(), log=lambda *_: None)
        self.assertEqual(client.calls["lookup"], 3)
        self.assertEqual(slept, [cs.APPLE_GAP_S, cs.APPLE_GAP_S])

    def test_lookup_failure_keeps_previous_art(self):
        r = art_roster()
        res1, state, _ = resolve(r, FakeApple({101: MZ_NEW, 102: MZ_OLD}), Checker())
        chk = Checker()
        down = FakeApple(fail=cs.AppleUnavailable("HTTP 429"))
        res2, state, client = resolve(r, down, chk, state=state, now=NOW + cs.DAY_MS)
        self.assertEqual(res2["art"], res1["art"])
        self.assertEqual(chk.calls, [])           # all cached
        self.assertEqual(len(down.urls), 1)       # one refused call, then Apple is off for the run
        self.assertTrue(client.down)

    def test_lookup_failure_first_run_uses_roster_apple_art(self):
        res, _, _ = resolve(art_roster(), FakeApple(fail=cs.AppleUnavailable("timeout")), Checker())
        self.assertEqual((res["art"]["aa"], res["source"]["aa"]), (MZ_OLD, "apple"))

    def test_show_without_apple_id_gets_feed_cover_and_search_is_cached(self):
        r = art_roster()
        apple = FakeApple({101: MZ_OLD, 102: MZ_OLD})
        res, state, client = resolve(r, apple, Checker())
        self.assertEqual((res["art"]["cc"], res["source"]["cc"]), ("https://cdn.example.com/cc-feed.jpg", "feed"))
        self.assertEqual(client.calls["search"], 1)
        self.assertIn("country=US", [u for u in apple.urls if "/search?" in u][0])
        self.assertIsNone(state["art"]["cc"]["appleId"])
        _, _, client2 = resolve(r, apple, Checker(), state=state, now=NOW + 6 * cs.DAY_MS)
        self.assertEqual(client2.calls["search"], 0)  # the miss is remembered for 7 days
        _, _, client3 = resolve(r, apple, Checker(), state=state, now=NOW + 8 * cs.DAY_MS)
        self.assertEqual(client3.calls["search"], 1)

    def test_search_matches_feed_url_canonically(self):
        r = art_roster()  # cc feed: https://example.com/cc.xml
        url = cs.APPLE_SEARCH + cs.urllib.parse.urlencode(
            {"media": "podcast", "entity": "podcast", "term": "Show cc", "country": "US", "limit": 25})
        apple = FakeApple({101: MZ_OLD, 102: MZ_OLD, 77: MZ_NEW}, {url: [
            {"collectionId": 55, "feedUrl": "https://other.example.com/cc.xml"},
            {"collectionId": 77, "feedUrl": "http://EXAMPLE.com/cc.xml/?utm=x"}]})
        res, state, _ = resolve(r, apple, Checker())
        self.assertEqual(state["art"]["cc"]["appleId"], 77)
        self.assertEqual((res["art"]["cc"], res["source"]["cc"]), (MZ_NEW, "apple"))
        self.assertEqual(cs.canon_feed("HTTPS://Feeds.Example.com/a/?x=1"), cs.canon_feed("http://feeds.example.com/a"))

    def test_failing_candidate_falls_through(self):
        r = art_roster()
        chk = Checker(bad={MZ_NEW, "https://cdn.example.com/aa-feed.jpg"})
        res, state, _ = resolve(r, FakeApple({101: MZ_NEW, 102: MZ_OLD}), chk)
        self.assertEqual((res["art"]["aa"], res["source"]["aa"]), (MZ_OLD, "roster"))
        # the failed ones are not retried within a day
        chk2 = Checker()
        resolve(r, FakeApple({101: MZ_NEW, 102: MZ_OLD}), chk2, state=state, now=NOW + 3600_000)
        self.assertNotIn(MZ_NEW, chk2.calls)

    def test_carry_over_is_last_resort(self):
        r = art_roster()
        prev = {"cc": {"artUrl": "https://old.example.com/cc.jpg"}}
        chk = Checker(bad={"https://cdn.example.com/cc-feed.jpg"})
        res, _, _ = resolve(r, FakeApple({101: MZ_OLD, 102: MZ_OLD}), chk, prev=prev)
        self.assertEqual((res["art"]["cc"], res["source"]["cc"]), ("https://old.example.com/cc.jpg", "carry"))

    def test_unverifiable_show_emitted_empty_and_counted(self):
        r = art_roster()
        r["shows"][2]["artUrlPublisher"] = "https://img.example.com/cc-pub.jpg"  # the fixture feeds carry no cover
        data = {s["feedUrl"]: feed(item(title="Ep of " + s["id"])) for s in r["shows"]}
        logs = []
        with tempfile.TemporaryDirectory() as tmp:
            rp = os.path.join(tmp, "r.json")
            with open(rp, "w", encoding="utf-8") as fh:
                json.dump(r, fh)
            bad = {"https://img.example.com/bb.jpg"}
            code = cs.run(rp, os.path.join(tmp, "out"), False, None, 20, prev_dir=os.path.join(tmp, "out"),
                          fetcher=data.__getitem__, now_ms=NOW, log=logs.append,
                          apple_get=lambda u: {"results": []}, verifier=lambda u: u not in bad, sleep=lambda s: None)
            wrote = os.path.exists(os.path.join(tmp, "out", "manifest.json"))
        # 1 of 3 empty is over 10 percent: the gate refuses both files (the show itself was kept, not dropped)
        self.assertEqual(code, 1)
        self.assertFalse(wrote)
        self.assertTrue([x for x in logs if x.startswith("GATE FAIL en") and "no cover art" in x])
        self.assertIn("ART MISSING bb", logs)
        line = [x for x in logs if x.startswith("art en:")][0]
        self.assertIn("3 shows, 2 with art", line)
        self.assertIn("1 missing", line)
        # the run summary counts them too
        self.assertIn("ART MISSING total: 1 of 3 shows without a verified cover: bb", logs)

    def test_ten_percent_gate(self):
        ids = tuple("s%02d" % i for i in range(10))
        r = roster(ids)
        data = {s["feedUrl"]: feed(item(title="Ep of " + s["id"])) for s in r["shows"]}
        shows, _, _ = cs.collect(r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)
        snap = cs.snapshot_for(r, "en", shows, NOW)
        snap["shows"][0]["artUrl"] = ""
        self.assertEqual(cs.gate(snap, r, "en"), [])            # 1 of 10 = 10 percent: passes
        snap["shows"][1]["artUrl"] = ""
        self.assertTrue([e for e in cs.gate(snap, r, "en") if "cover art" in e])  # 2 of 10: fails

    def test_state_round_trip_and_corrupt_recovery(self):
        r = art_roster()
        r["shows"][2]["artUrlPublisher"] = "https://img.example.com/cc-pub.jpg"  # the fixture feeds carry no cover
        data = {s["feedUrl"]: feed(item(title="Ep of " + s["id"])) for s in r["shows"]}
        with tempfile.TemporaryDirectory() as tmp:
            rp = os.path.join(tmp, "r.json")
            with open(rp, "w", encoding="utf-8") as fh:
                json.dump(r, fh)
            out = os.path.join(tmp, "out")

            def go(chk, now):
                code = cs.run(rp, out, False, None, 20, prev_dir=out, fetcher=data.__getitem__, now_ms=now,
                              log=lambda *_: None, apple_get=FakeApple({101: MZ_NEW, 102: MZ_OLD}), verifier=chk,
                              sleep=lambda s: None)
                with open(os.path.join(out, "state.json"), encoding="utf-8") as fh:
                    return code, json.load(fh)
            c1 = Checker()
            code, st = go(c1, NOW)
            self.assertEqual(code, 0)
            self.assertEqual(len(c1.calls), 3)
            self.assertEqual(st["art"]["aa"]["source"], "apple")
            self.assertEqual(set(st["art"]["aa"]) >= {"url", "verifiedAt", "source", "appleId", "appleSearchedAt"}, True)
            c2 = Checker()
            go(c2, NOW + 3600_000)
            self.assertEqual(c2.calls, [])  # the cache answers
            with open(os.path.join(out, "state.json"), "w", encoding="utf-8") as fh:
                fh.write("{not json")
            c3 = Checker()
            code, st = go(c3, NOW + 7200_000)
            self.assertEqual(code, 0)
            self.assertEqual(len(c3.calls), 3)  # everything re-verified
            self.assertIn("art", st)

    def test_cache_prevents_repeat_requests_within_7_days(self):
        r = art_roster()
        apple = FakeApple({101: MZ_NEW, 102: MZ_OLD})
        _, state, _ = resolve(r, apple, Checker())
        c2 = Checker()
        resolve(r, apple, c2, state=state, now=NOW + 6 * cs.DAY_MS - 1)
        self.assertEqual(c2.calls, [])
        c3 = Checker()
        resolve(r, apple, c3, state=state, now=NOW + 7 * cs.DAY_MS)
        self.assertEqual(len(c3.calls), 3)

    def test_feed_cover_parsed(self):
        it = '<itunes:image href="http://img.example.com/c.jpg"/>'
        rss = "<image><url>https://img.example.com/r.jpg</url><title>T</title></image>"
        self.assertEqual(cs.parse_feed(chan(it + rss))["image"], "http://img.example.com/c.jpg")
        self.assertEqual(cs.parse_feed(chan(rss))["image"], "https://img.example.com/r.jpg")
        broken = chan(rss + it + "<x>&nbsp;</x>")
        self.assertEqual(cs.parse_feed(broken)["parser"], "rx")
        self.assertEqual(cs.parse_feed(broken)["image"], "http://img.example.com/c.jpg")
        fa = {}
        r = roster(("aa",))
        cs.collect(r, 20, NOW, fetcher=lambda u: chan(it), log=lambda *_: None, feed_art=fa)
        self.assertEqual(fa, {"aa": "https://img.example.com/c.jpg"})  # upgraded to https

    def test_art_fields_optional_mandatory_fields_required(self):
        r = roster()
        for k in ("artUrl", "link"):
            r["shows"][0].pop(k, None)
        self.assertEqual(cs.validate_roster(r), [])
        for k in ("tier", "topicNote", "addedBy"):
            r2 = copy.deepcopy(r); del r2["shows"][0][k]
            self.assertTrue(cs.validate_roster(r2), k)


TOOLS = os.path.join(os.path.dirname(ROOT), "App Market Submission", "_catalog_state", "tools")


def _load_tool(name):
    spec = importlib.util.spec_from_file_location(name + "_t", os.path.join(TOOLS, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class ReleasePii(unittest.TestCase):
    """Dec 10: the OEM release gate refused a seed whose episode title carried a glued handle."""

    @unittest.skipUnless(os.path.exists(os.path.join(TOOLS, "pii_lib.py"))
                         and os.path.exists(os.path.join(TOOLS, "gate_appning_aug17.py")), "release tools not on this machine")
    def test_vendored_patterns_identical(self):
        lib, g = _load_tool("pii_lib"), _load_tool("gate_appning_aug17")
        self.assertEqual((cs.REL_PII.pattern, cs.REL_PII.flags), (lib.PII.pattern, lib.PII.flags))
        self.assertEqual(cs.REL_ALLOW, lib.ALLOW)
        self.assertEqual((cs.REL_EMAIL_RE.pattern, cs.REL_EMAIL_RE.flags), (g.EMAIL_RE.pattern, g.EMAIL_RE.flags))
        self.assertEqual((cs.REL_PARTIAL_EMAIL_RE.pattern, cs.REL_PARTIAL_EMAIL_RE.flags),
                         (g.PARTIAL_EMAIL_RE.pattern, g.PARTIAL_EMAIL_RE.flags))
        self.assertEqual(cs.REL_REAL_TLDS, g.REAL_TLDS)
        self.assertEqual(cs.REL_EMAIL_ALLOW_DOMAINS, g.EMAIL_ALLOW_DOMAINS)
        self.assertEqual(cs.REL_EMAIL_ALLOW_EXACT, g.EMAIL_ALLOW_EXACT)
        # same verdicts as the originals on a mixed sample
        sample = "x ft.@guest a.b@gma c@d.com admin@soundica.app C:/Users/q https://h.example/@me BTS @ Seoul"
        mine = set(cs.release_pii_hits(sample))
        theirs = set(lib.scan_text(sample)) | g._emails_in(sample) | g._partial_emails_in(sample)
        self.assertEqual(mine, theirs)
        # the owner needles: same set (as digests), and each one is found in both encodings and
        # missed when its case changes, exactly like the gate's byte search
        self.assertEqual({(n[:2], len(n), hashlib.sha256(n).hexdigest()) for n in g.NEEDLES}, set(cs.REL_NEEDLES))
        for n in g.NEEDLES:
            k = cs.REL_NEEDLES.index((n[:2], len(n), hashlib.sha256(n).hexdigest()))
            for body in (b"text " + n + b" text", ("text " + n.decode() + " text").encode("utf-16le")):
                self.assertEqual(cs.needle_hits(body), ["needle#%d" % k])
                self.assertTrue(cs.release_pii_hits_bytes(body))
            self.assertEqual(cs.needle_hits(n.swapcase()), [])

    def test_needle_in_episode_text_drops_row_and_fails_gate(self):
        # "OneDrive" is one of the gate's needles (a product name, so it can be named here)
        x = feed(item(title="Cloud news", guid="c1", url="https://cdn.example.com/c1.mp3",
                      desc="Outages hit Outlook, Teams, OneDrive and more today.")
                 + item(title="Other news", guid="c2", url="https://cdn.example.com/c2.mp3",
                        desc="Phones and laptops this week, a long talk."))
        dropped = []
        e = cs.episodes_from_feed(cs.parse_feed(x), 20, NOW, dropped)
        self.assertEqual([r["t"] for r in e], ["Other news"])
        self.assertEqual(len(dropped), 1)
        r = roster(("aa", "bb"))
        data = {s["feedUrl"]: feed(item(title="Ep of " + s["id"])) for s in r["shows"]}
        shows, _, _ = cs.collect(r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)
        snap = cs.snapshot_for(r, "en", shows, NOW)
        bad = copy.deepcopy(snap); bad["shows"][0]["episodes"][0]["d"] = "Sync with OneDrive tonight"
        self.assertTrue([x for x in cs.gate(bad, r, "en") if "release-gate" in x])

    def test_title_handles(self):
        cases = {
            "WayV live (ft. @some_artist)": "WayV live (ft. some_artist)",
            "WayV live (ft.@some_artist)": "WayV live (ft. some_artist)",
            "@kpopfan talks comebacks": "kpopfan talks comebacks",
            "Thanks @guest_one! Part 2": "Thanks guest_one! Part 2",
            "With @guest_two, @guest_three.": "With guest_two, guest_three.",
            "Mail fan.mail@example.com now": "Mail now",
            "BTS live in Seoul, part 2": "BTS live in Seoul, part 2",  # control: no "@", unchanged
            "Live @ Seoul tonight": "Live @ Seoul tonight",            # control: a spaced "at" is not a handle
        }
        for raw, want in cases.items():
            got = cs.clean_title(raw)
            self.assertEqual(got, want, raw)
            self.assertEqual(cs.release_pii_hits(got), [], raw)

    def test_descriptions_remove_glued_and_partial(self):
        d = cs.clean_desc("Our guest is ft.@some_artist this week, ask name@gma for more.")
        self.assertEqual(cs.release_pii_hits(d), [], d)
        self.assertNotIn("some_artist", d)

    def test_show_title_and_publisher(self):
        r = roster(("aa", "bb"))
        r["shows"][0]["title"] = "Talk with @host_one"
        r["shows"][0]["publisher"] = "Pub ft.@host_two"
        data = {s["feedUrl"]: feed(item(title="Ep of " + s["id"])) for s in r["shows"]}
        shows, _, _ = cs.collect(r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)
        self.assertEqual((shows["aa"]["title"], shows["aa"]["publisher"]), ("Talk with host_one", "Pub ft. host_two"))
        self.assertEqual(cs.gate(cs.snapshot_for(r, "en", shows, NOW), r, "en"), [])

    def test_row_that_still_hits_is_dropped_and_guid_hashed(self):
        x = feed(item(title="Bad audio", guid="1", url="https://cdn.example.com/u/ab@cd/a.mp3")
                 + item(title="Good one", guid="777@podhost", url="https://cdn.example.com/b.mp3"))
        dropped = []
        e = cs.episodes_from_feed(cs.parse_feed(x), 20, NOW, dropped)
        self.assertEqual([x["t"] for x in e], ["Good one"])
        self.assertEqual(len(dropped), 1)
        self.assertTrue(e[0]["g"].startswith("h:"))
        self.assertEqual(cs.release_pii_hits(cs.to_bytes(e[0]).decode("utf-8")), [])

    def test_gate_fails_on_any_release_hit(self):
        r = roster(("aa", "bb"))
        data = {s["feedUrl"]: feed(item(title="Ep of " + s["id"])) for s in r["shows"]}
        shows, _, _ = cs.collect(r, 20, NOW, fetcher=data.__getitem__, log=lambda *_: None)
        snap = cs.snapshot_for(r, "en", shows, NOW)
        self.assertEqual(cs.gate(snap, r, "en"), [])  # control
        for field in ("t", "g"):
            bad = copy.deepcopy(snap); bad["shows"][0]["episodes"][0][field] = "Guest ft.@someone"
            self.assertTrue([x for x in cs.gate(bad, r, "en") if "release-gate" in x], field)
        bad = copy.deepcopy(snap); bad["shows"][0]["link"] = "https://x.example/me@home"
        self.assertTrue([x for x in cs.gate(bad, r, "en") if "release-gate" in x])

    def test_scan_is_linear_on_long_words(self):
        import time as _t
        t0 = _t.time()
        cs.release_pii_hits("x" * 300_000 + " a@b")
        self.assertLess(_t.time() - t0, 2.0)


if __name__ == "__main__":
    unittest.main()
