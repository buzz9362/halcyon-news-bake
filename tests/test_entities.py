"""Dec 24 2026: every named or numeric character code is decoded before a story is voiced or listed.

clean_text() (the voiced text) knew four codes and decode_entities() (the stored title and summary) 73.
Any other one ("&euro;", "&iquest;", "&zwnj;") was read aloud and shown in the car as raw text.

Run from the repo root:  python -m pytest tests -q
Positive control: BAKE_PY=<bake.py before Dec 24 2026> python -m pytest tests/test_entities.py; the tests
marked CONTROL fail there.
"""
import os
import re
import unittest
from html.entities import name2codepoint

import test_feed_quality as fq
import test_throttle as tt

bake = tt.bake
RAW_CODE = re.compile(r"&(?:#\w+|[a-zA-Z][a-zA-Z0-9]*);")


def old_clean_text(t):
    """The rule of clean_text before Dec 24 2026."""
    t = re.sub(r"<[^>]+>", " ", t or "")
    t = t.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")
    return re.sub(r"\s+", " ", t).strip()


SEEN = [
    # A real title of Thanh Nien (Kpop Tropic, Tinh Tu), then codes of other live feeds.
    ("&Aacute;i nữ xinh đẹp, t&agrave;i năng của &#039;minh tinh đẹp nhất nước &Yacute;&#039;",
     "Ái nữ xinh đẹp, tài năng của 'minh tinh đẹp nhất nước Ý'"),
    ("Si&ecirc;u El Nino đạt cực đại 3,7&deg;C", "Siêu El Nino đạt cực đại 3,7°C"),
    ("A $299 &zwnj;Apple TV&zwnj; for you", "A $299 Apple TV for you"),
    ("&iquest;Qu&eacute; pasa? &iexcl;Hola!", "¿Qué pasa? ¡Hola!"),
    ("5 &euro; &rarr; 6 &pound;", "5 € → 6 £"),
    ("1&frac12; m&sup2; &bull; 1&ordm; &oelig;uvre &middot; 2&times;", "1½ m² • 1º œuvre · 2×"),
    ("&amp;zwnj;Apple&amp;zwnj; 5 &amp;euro; it&amp;#8217;s", "Apple 5 € it’s"),
]


class Codes(unittest.TestCase):
    def test_codes_of_live_feeds_decode(self):   # CONTROL
        for raw, want in SEEN:
            with self.subTest(raw):
                self.assertRegex(old_clean_text(raw), RAW_CODE)
                self.assertEqual(want, bake.clean_text(raw))
                self.assertEqual(want, bake.decode_entities(raw))

    def test_every_name_of_html_4_and_apos(self):   # CONTROL
        self.assertEqual(252, len(name2codepoint))
        for n in list(name2codepoint) + ["apos"]:
            for f in (bake.clean_text, bake.decode_entities):
                out = f(f"a&{n};b")
                self.assertNotRegex(out, RAW_CODE, f"{f.__name__} {n}")
                self.assertTrue(out.startswith("a") and out.endswith("b"), f"{f.__name__} {n}: {out!r}")

    def test_spaces_and_invisible_names(self):   # CONTROL
        for f in (bake.clean_text, bake.decode_entities):
            self.assertEqual("a b c d e", f("a&nbsp;b&ensp;c&emsp;d&thinsp;e"))
            self.assertEqual("weekend", f("week&shy;end&zwj;&zwnj;&lrm;&rlm;"))

    def test_the_order_of_clean_text(self):   # CONTROL
        # Tags out first, so a decoded "<" never opens a tag; white space last, so a decoded space collapses.
        self.assertEqual("3 < 5 and 7 > 6", bake.clean_text("<p>3 &lt; 5 and 7 &gt; 6</p>"))
        self.assertEqual("a b", bake.clean_text(" a&nbsp; &#160;&thinsp;b&nbsp;"))
        self.assertEqual("R&B", bake.clean_text("R&amp;B"))
        self.assertEqual("it's it's", bake.clean_text("it&#x27;s it&#X27;s"))

    def test_low_quotes_match_their_closing_marks(self):   # CONTROL
        self.assertEqual("\"Hallo\" 'Welt'", bake.decode_entities("&bdquo;Hallo&ldquo; &sbquo;Welt&lsquo;"))

    def test_what_is_no_code_stays(self):
        for s in ("AT&T; plan", "&TEAM; returns", "AMPERS&ONE & more", "&foo;", "&nbsp", "&#99999999;", "&#xD83D;"):
            self.assertEqual(s, bake.clean_text(s))
        for s in ("AT&T; plan", "&TEAM; returns", "AMPERS&ONE & more", "&foo;"):
            self.assertEqual(s, bake.decode_entities(s))


class VoicedOnce(unittest.TestCase):
    """The MP3 key is the hash of the story id, never of its text: better text voices nothing again."""

    def test_only_new_stories_are_voiced_and_the_list_is_clean(self):   # CONTROL (the stored title)
        w = tt.World(["zza_en"], fresh=1, old=5)
        feed = w.requests.feeds["https://t/zza_en"]
        for a in feed:
            a["title"] = a["title"].replace("headline", "&euro; headline")
            a["summary"] = "Costs 5 &euro; &rarr; 6 &amp;euro; now."
        voiced = []

        def tts(text, lang, tld):
            voiced.append(text)
            return b"mp3"
        # The one-time re-voice modes pick stories by the age of their MP3; with none of them running,
        # any synth below comes from the text change alone.
        rc, _out, _ = w.run(tts, revoice_apps={"zza"}, last_day={})
        self.assertEqual(0, rc)
        self.assertEqual(1, len(voiced), voiced)
        self.assertIn("zza_en-f0", voiced[0])
        self.assertIn("5 € → 6 € now", voiced[0])
        items = w.s3.manifest("zza_en")
        self.assertEqual(6, len(items))
        for a in items:
            self.assertNotRegex(a["title"] + a["summary"], RAW_CODE)
            if "-o" in a["id"]:
                self.assertEqual(b"old", w.s3.objs[bake.article_key(a["id"])][0])


@unittest.skipUnless(os.path.isdir(fq.APPS_ROOT), "App Market Submission is not beside this repo")
class AppParity(unittest.TestCase):
    def test_the_table_is_the_one_of_html_entities_kt(self):
        found = 0
        for app in fq.NEWS_APPS:
            for dp, _dn, fns in os.walk(os.path.join(fq.APPS_ROOT, f"{app}-app", "app", "src", "main")):
                if "HtmlEntities.kt" not in fns:
                    continue
                found += 1
                with open(os.path.join(dp, "HtmlEntities.kt"), encoding="utf-8") as f:
                    src = f.read()
                parts = "".join(re.findall(r'"([^"]*)"', src[src.index("val CODES ="):])).split(" ")
                table = {parts[i]: chr(int(parts[i + 1])) for i in range(0, len(parts), 2)}
                for n, c in table.items():
                    self.assertEqual(c, bake._ENTITY[n], f"{app} {n}")
                self.assertEqual({"nbsp", "ensp", "emsp", "thinsp", "zwnj", "zwj", "lrm", "rlm", "shy", "apos"},
                                 set(bake._ENTITY) - set(table), app)
        if not found:
            self.skipTest("no app has HtmlEntities.kt yet")


if __name__ == "__main__":
    unittest.main()
