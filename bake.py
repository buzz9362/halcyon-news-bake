"""
halcyon-news-bake — pre-bake MP3s for the 6 Halcyon Audio news apps so the
Android Automotive OS flavors play real audio URLs through ExoPlayer (no
system TTS dependency, no MainActivity wake-up, no audio-focus shims).

Uses gTTS (Google Translate TTS, free, no auth; it does answer 429 to a busy
datacenter IP, see ThrottleBreaker) — we
switched from edge-tts because Microsoft blocks the Edge synthesis endpoint
from GitHub Actions / cloud datacenter IPs (403 WSServerHandshakeError).

Architecture:
  1. For each app, fetch its Cloudflare Worker feed across all categories.
  2. For each article, compute a stable MP3 key = sha256(article.id)[:32] + ".mp3".
  3. If the key already exists in R2, skip. Otherwise, synthesize with gTTS
     in the app's primary language and upload to R2 with a long Cache-Control.
  4. Public URL pattern: https://pub-<r2-hash>.r2.dev/<key>
     The app predicts the same URL deterministically and hands it to ExoPlayer.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sys
import time
import traceback
import unicodedata
from html.entities import name2codepoint
from io import BytesIO
from typing import Any

import boto3
import requests
from botocore.exceptions import ClientError
from gtts import gTTS

# ---------- Configuration --------------------------------------------------

R2_ACCESS_KEY = os.environ["R2_ACCESS_KEY_ID"]
R2_SECRET_KEY = os.environ["R2_SECRET_ACCESS_KEY"]
R2_ENDPOINT = os.environ["R2_ENDPOINT_URL"]
R2_BUCKET = os.environ.get("R2_BUCKET", "halcyon-news-tts")

# Per-app primary gTTS language code. Bake server speaks the article
# title + summary in this language. The phone in-app path keeps using real-time
# system TTS for language switches; AAOS uses these pre-baked MP3s only.
APPS: list[dict[str, Any]] = [
    {
        "slug": "kpop",
        "phonetics": "kpop_en",
        "feed_url": "https://kpop-today.soundica.app/feed",
        "lang": "en",
        "tld": "us",
        "categories": ["latest", "trending", "charts"],
    },
    # bollywood is now driven by the MANIFESTS passes below (manifest = source of
    # truth for the appning app), so it is intentionally NOT in the broad APPS loop.
    {
        "slug": "anime",
        "phonetics": "anime_en",
        "feed_url": "https://anime-brief.soundica.app/feed",
        "lang": "en",
        "tld": "us",
        "categories": ["latest", "trending", "charts"],
    },
    {
        "slug": "tropic",
        "phonetics": "tropic_en",
        "feed_url": "https://kpop-tropic.soundica.app/feed",
        "lang": "en",
        "tld": "us",
        "categories": ["latest", "trending", "charts"],
    },
    {
        "slug": "hype",
        "phonetics": "hype_id",
        "feed_url": "https://hype-id.soundica.app/feed",
        "lang": "id",
        "tld": "co.id",
        "categories": ["latest", "trending", "charts"],
    },
    {
        "slug": "tinh",
        "phonetics": "tinh_vi",
        "feed_url": "https://tinh-tu.soundica.app/feed",
        "lang": "vi",
        "tld": "com.vn",
        "categories": ["latest", "trending", "charts"],
    },
]

# Manifest passes (Jun 9 2026): the appning app reads these R2 JSON manifests
# DIRECTLY (NOT the live worker feed), so it is immune to Cloudflare per-colo feed
# divergence (baker colo != car colo saw different rotating windows -> 404). Each
# bake_manifest() fetches the EXACT url the appning app fetches, bakes any missing
# MP3, and writes a manifest listing ONLY ids whose MP3 is CONFIRMED present in R2 —
# so the car can never request an un-baked id -> no "Source error". URLs mirror the
# appning NewsApi.fetchFromBackend reads: /feed (en) and /feed?lang=hi (hi).
MANIFESTS: list[dict[str, Any]] = [
    {"manifest": "bollywood_en", "feed_url": "https://bollywood-today.soundica.app/feed",
     "lang": "en", "tld": "us", "phonetics": "bollywood"},
    {"manifest": "bollywood_hi", "feed_url": "https://bollywood-today.soundica.app/feed?lang=hi",
     "lang": "hi", "tld": "co.in", "phonetics": "bollywood_hi"},
    # Jun 9 2026 — 5 sibling apps ported to the same appning manifest architecture.
    {"manifest": "kpop_en",   "feed_url": "https://kpop-today.soundica.app/feed",          "lang": "en", "tld": "us",     "phonetics": "kpop_en"},
    {"manifest": "kpop_es",   "feed_url": "https://kpop-today.soundica.app/feed?lang=es",  "lang": "es", "tld": "es",     "phonetics": "kpop_es"},
    {"manifest": "kpop_pt",   "feed_url": "https://kpop-today.soundica.app/feed?lang=pt",  "lang": "pt", "tld": "com.br", "phonetics": "kpop_pt"},
    {"manifest": "anime_en",  "feed_url": "https://anime-brief.soundica.app/feed",         "lang": "en", "tld": "us",     "phonetics": "anime_en"},
    {"manifest": "tropic_en", "feed_url": "https://kpop-tropic.soundica.app/feed",         "lang": "en", "tld": "us",     "phonetics": "tropic_en"},
    {"manifest": "tropic_id", "feed_url": "https://kpop-tropic.soundica.app/feed?lang=id", "lang": "id", "tld": "co.id",  "phonetics": "tropic_id"},
    {"manifest": "tropic_vi", "feed_url": "https://kpop-tropic.soundica.app/feed?lang=vi", "lang": "vi", "tld": "com.vn", "phonetics": "tropic_vi"},
    {"manifest": "hype_id",   "feed_url": "https://hype-id.soundica.app/feed",             "lang": "id", "tld": "co.id",  "phonetics": "hype_id"},
    {"manifest": "tinh_vi",   "feed_url": "https://tinh-tu.soundica.app/feed",             "lang": "vi", "tld": "com.vn", "phonetics": "tinh_vi"},
    # Circuitly (tech news) — appning baked-MP3. App fetches circuitly_<lang>.json. Worker
    # serves en/es/pt/vi/de/fr/it (ko/ja in the worker are unused — the app dropped them).
    # No phonetics CSV yet (tech terms read fine in gTTS; the unknown key is a no-op like anime_en).
    {"manifest": "circuitly_en", "feed_url": "https://circuitly.soundica.app/feed",          "lang": "en", "tld": "us",     "phonetics": "circuitly_en"},
    {"manifest": "circuitly_es", "feed_url": "https://circuitly.soundica.app/feed?lang=es",  "lang": "es", "tld": "es",     "phonetics": "circuitly_es"},
    {"manifest": "circuitly_pt", "feed_url": "https://circuitly.soundica.app/feed?lang=pt",  "lang": "pt", "tld": "com.br", "phonetics": "circuitly_pt"},
    {"manifest": "circuitly_vi", "feed_url": "https://circuitly.soundica.app/feed?lang=vi",  "lang": "vi", "tld": "com.vn", "phonetics": "circuitly_vi"},
    {"manifest": "circuitly_de", "feed_url": "https://circuitly.soundica.app/feed?lang=de",  "lang": "de", "tld": "de",     "phonetics": "circuitly_de"},
    {"manifest": "circuitly_fr", "feed_url": "https://circuitly.soundica.app/feed?lang=fr",  "lang": "fr", "tld": "fr",     "phonetics": "circuitly_fr"},
    {"manifest": "circuitly_it", "feed_url": "https://circuitly.soundica.app/feed?lang=it",  "lang": "it", "tld": "it",     "phonetics": "circuitly_it"},
    # Tickerly (finance news) — appning baked-MP3. Worker serves en/es/pt/vi/id/de/fr/it/hi,
    # matching the app's full 9-language AppLanguage enum. (hi was skipped until Jul 10 2026
    # because the worker had no Hindi finance sources; it now has 6 — Money9live/Amar
    # Ujala/Prabhat Khabar — and ?lang=hi serves a healthy 60-item window.)
    {"manifest": "tickerly_en", "feed_url": "https://tickerly.soundica.app/feed",          "lang": "en", "tld": "us",     "phonetics": "tickerly_en"},
    {"manifest": "tickerly_es", "feed_url": "https://tickerly.soundica.app/feed?lang=es",  "lang": "es", "tld": "es",     "phonetics": "tickerly_es"},
    {"manifest": "tickerly_pt", "feed_url": "https://tickerly.soundica.app/feed?lang=pt",  "lang": "pt", "tld": "com.br", "phonetics": "tickerly_pt"},
    {"manifest": "tickerly_vi", "feed_url": "https://tickerly.soundica.app/feed?lang=vi",  "lang": "vi", "tld": "com.vn", "phonetics": "tickerly_vi"},
    {"manifest": "tickerly_id", "feed_url": "https://tickerly.soundica.app/feed?lang=id",  "lang": "id", "tld": "co.id",  "phonetics": "tickerly_id"},
    {"manifest": "tickerly_de", "feed_url": "https://tickerly.soundica.app/feed?lang=de",  "lang": "de", "tld": "de",     "phonetics": "tickerly_de"},
    {"manifest": "tickerly_fr", "feed_url": "https://tickerly.soundica.app/feed?lang=fr",  "lang": "fr", "tld": "fr",     "phonetics": "tickerly_fr"},
    {"manifest": "tickerly_it", "feed_url": "https://tickerly.soundica.app/feed?lang=it",  "lang": "it", "tld": "it",     "phonetics": "tickerly_it"},
    {"manifest": "tickerly_hi", "feed_url": "https://tickerly.soundica.app/feed?lang=hi",  "lang": "hi", "tld": "co.in",  "phonetics": "tickerly_hi"},
]

MAX_TEXT_LEN = 4000      # Edge-TTS handles ~8k cleanly, cap at 4k for AAOS cadence
FAIR_USE_SNIPPET = 350   # match the app's Article.kt snippet(maxChars=350) for
                         # ALL_RIGHTS_RESERVED sources — the baked audio must not
                         # reproduce more of a publisher's text than the app shows.
MIN_TEXT_LEN = 20        # below this, the article is just a stub — skip
FEED_TIMEOUT_S = 30
MAX_NEW_BAKES_PER_APP = 30   # cap so one app can't exhaust the GHA timeout
MAX_NEW_HINDI_BAKES = 80     # Hindi gets a higher cap: the Amar Ujala feed rotates its
                             # ~60-item window every cycle, so a low cap left most of the
                             # live ids un-baked -> the app 404'd ("Source error").
# Jul 11 2026 — manifest carry-forward (fixes tickerly car thinness, QAB-audit finding):
# fast-rotating feeds (finance) rotate their 60-item window faster than gTTS rate
# limits let one run bake, so a window-only manifest stalled at the ~10 newest
# confirmed ids forever (tickerly vi/de/fr/it/hi sat at 8-12 items while the live
# feed had 60). Previously-manifested items are carried forward — their MP3s are in
# R2 by construction (a manifest never lists an un-baked id and the bucket keeps an
# MP3 for 14 days) — until they age out or the cap trims them.
CARRY_MAX_AGE_MS = 72 * 3600 * 1000  # carried items older than 72h drop off
MAX_MANIFEST_ITEMS = 80              # newest-first cap on the merged manifest
CARRY_SOURCE_CAP = max(10, MAX_MANIFEST_ITEMS // 4)  # r1116 CN-04: one outlet's share of the carry-forward
# Oct 8 2026 (r1007 BK, BAKER-3): a feed-window item older than this is neither baked nor listed.
# The carry-forward already stops at 72 h, but window items had no age limit, so a slow feed kept
# months-old stories on the car: kpop_es reached back 5,037 h (HallyuReviews roundups from May),
# kpop_pt 6,649 h (Metropoles, March). Two weeks keeps every manifest's real recent tail (on Oct 8
# kpop_es keeps 40 of 52 items, kpop_pt 51 of 78; no other manifest held anything past 77 h).
# Undated items (publishedAtMs 0) are left alone. Applies to every manifest; only es/pt hit it today.
WINDOW_MAX_AGE_MS = 14 * 24 * 3600 * 1000

# Jun 9 2026 — per-app pronunciation tables (copied from each app's
# assets/phonetics_en.csv). gTTS ignores the in-app CSV, so apply the same
# respellings here before synthesis. Tuned for Google TTS English.
import re as _re
PHONETICS = {
    "bollywood": "phonetics/bollywood_en.csv",
    "bollywood_hi": "phonetics/bollywood_hi.csv",
    "kpop_en": "phonetics/kpop_en.csv",
    "kpop_es": "phonetics/kpop_es.csv",
    "kpop_pt": "phonetics/kpop_pt.csv",
    "tropic_en": "phonetics/tropic_en.csv",
    "tropic_id": "phonetics/tropic_id.csv",
    "tropic_vi": "phonetics/tropic_vi.csv",
    "hype_id": "phonetics/hype_id.csv",
    "tinh_vi": "phonetics/tinh_vi.csv",
    # Sep 26 2026: anime_en now has a table (the Anime Brief app's own respellings plus
    # the Japanese names with ou/ei/uu or macron vowels that English TTS misreads).
    "anime_en": "phonetics/anime_en.csv",
    "tickerly_en": "phonetics/tickerly_en.csv",
    "tickerly_id": "phonetics/tickerly_id.csv",
    "tickerly_vi": "phonetics/tickerly_vi.csv",
}
# Every manifest whose table file exists is mapped (P2 added audited header-only tables for
# the 13 circuitly/tickerly manifests), so no manifest is voiced without its table.
for _m in MANIFESTS:
    _rel = f"phonetics/{_m['phonetics']}.csv"
    if _m["phonetics"] not in PHONETICS and os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), _rel)):
        PHONETICS[_m["phonetics"]] = _rel

# Sep 26 2026 (owner: "names in capital letters are read as letters"; "apply the
# existing rules properly"). For these tables the text is prepared the way the apps'
# device preprocess prepares it before the table runs:
#   1. the curly apostrophe is folded to the straight one the table keys use
#      ("Girls’ Generation" never matched the key "Girls' Generation");
#   2. a stray ALL-CAPS word ("EXCLUSIVE", "JENNIE", "SEKIRO") becomes Title case so
#      gTTS reads it as a word, not letter by letter. Short tokens (<= 3 letters),
#      tokens without a vowel (BTS, NCT, SNSD, JTBC) and the letter-style acronyms
#      below keep their capitals. Table keys match case-insensitively, so a caps key
#      ("BLACKPINK", "AKMU") still gets its respelling;
#   3. a key that starts or ends with a non-word character ("&TEAM", "(G)I-DLE",
#      "D.O.", "f(x)") is anchored with lookarounds; `\b` next to such a character
#      only matched when a letter touched it, so those rows never fired.
# Opt-in per table so other apps' tables change only when their lane opts them in.
SPEECH_NORMALIZE = {
    "kpop_en", "kpop_es", "kpop_pt", "anime_en", "tropic_en", "tropic_id", "tropic_vi",
    # P2 lane tables (opted in by P2, Sep 26 2026). A manifest without a table still
    # gets the apostrophe fold and the caps pass.
    "bollywood", "bollywood_hi", "hype_id", "tinh_vi",
    "circuitly_en", "circuitly_es", "circuitly_pt", "circuitly_vi", "circuitly_de", "circuitly_fr", "circuitly_it",
    "tickerly_en", "tickerly_es", "tickerly_pt", "tickerly_vi", "tickerly_id", "tickerly_de", "tickerly_fr",
    "tickerly_it", "tickerly_hi",
}
# Letter-style acronyms of 4+ letters that contain a vowel (the rest keep their caps anyway).
# K-pop / anime (P1), plus the device keep-sets of the P2 apps and Soundica FM (P3), so
# the baked car audio and the phone/AAOS TTS keep the same capitals.
LETTER_ACRONYMS = {
    "BTOB", "AOMG", "ADHD", "CSAT", "RIAJ", "SPOTV", "KCON", "NCAA", "OECD", "IPTV", "IIFA",
    "BCCI", "FWICE", "ICICI", "IMAX", "IMDB",
    "AMOLED", "ANPD", "AOSP", "ASML", "BMVI", "CATL", "EEUU", "HDMI", "ICLR", "IEEE", "IPAD", "JMGO", "OCDE",
    "OLED", "POLED", "PUBG", "QLED", "RDNA", "RGEV", "RTVE", "TGIQF", "UEFI", "USAF", "WLAN",
    "AAHL", "AAPL", "ADBE", "AMRT", "APUS", "AVGO", "BASF", "BBCA", "BBVA", "BCRA", "BIDV", "BPER", "DPIIT",
    "EBUS", "EMEA", "EPFO", "ESDM", "FSSAI", "FTSE", "GOOG", "GOOGL", "HOFC", "IBGE", "IBJA", "IBOV", "ICMS",
    "IFIX", "IHSG", "INDFUT", "INKP", "INPS", "INTC", "IPCA", "IRDAI", "ISIN", "MBMA", "MSCI", "MSME", "NPCI",
    "NTRA", "NVDA", "ORCL", "PSEL", "PTFI", "PYPL", "SPBU", "TSLA", "UBND", "UKOIL", "UMKM", "USDC", "USDT",
    "USGS", "USTR", "WDAY", "WEGZY", "ANTV", "BPOM", "ITDC", "OOTD", "RCTI", "TVRI", "NSƯT", "TAND",
    "IRCTC", "NHTSA", "USMCA", "NAACP", "AICTE", "UPITS", "UEFA", "OPEC",
    # Short (2-3 letter) acronyms that keep their letters even in a shouting headline. WHO is
    # deliberately absent: it is the organization or the word "who", so it keeps its capitals
    # in a normal sentence (not a short word) and becomes "Who" only when the headline shouts.
    "BTS", "NCT", "TXT", "UFC", "CEO", "USA", "OMG", "OST", "EP", "LP", "AI", "IA", "UK", "US", "EU", "UE",
    "UN", "IPO", "ETF", "AAA", "MMA", "SMA", "AOA", "INI", "JYP", "EUA", "GDA", "KST", "OTT", "IFA", "UPI",
    "EMI", "ATM", "ID", "IU", "OK", "UV", "EV",
    # P2 pools (v2 review): letter-style in their headlines and datelines.
    "RBI", "SBI", "KYC", "SME", "MSI", "PMI", "AFX",
}
_VOWELS = set("AEIOU")
# FORCE_APP="bollywood" (or "all") re-bakes that app ignoring the R2 cache +
# per-app cap, so a pronunciation/voice change overwrites the old audio.
FORCE_APP = os.environ.get("FORCE_APP", "").strip().lower()

_phon_cache: dict[str, list] = {}
def load_phonetics(slug: str) -> list:
    if slug in _phon_cache:
        return _phon_cache[slug]
    rules: list[tuple[str, str]] = []
    path = PHONETICS.get(slug)
    if path and os.path.exists(path):
        seen: set[str] = set()
        with open(path, encoding="utf-8-sig") as f:
            for i, line in enumerate(f):
                if i == 0:
                    continue
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                c = line.find(",")
                if c <= 0:
                    continue
                frm, to = line[:c].strip(), line[c + 1:].strip()
                if not frm or not to or frm.lower() in seen:
                    continue
                seen.add(frm.lower())
                rules.append((frm, to))
        rules.sort(key=lambda r: len(r[0]), reverse=True)  # longest first
        print(f"[{slug}] loaded {len(rules)} phonetic rules from {path}")
    _phon_cache[slug] = rules
    return rules

def _has_vowel(tok: str) -> bool:
    for i, ch in enumerate(tok):
        base = unicodedata.normalize("NFD", ch)[0].upper()
        if base in _VOWELS or (base == "Y" and i > 0):
            return True
    return False

# Common 2-3 letter words that are Title-cased when written in capitals ("THE", "LA", "DAN");
# short acronyms (BTS, CEO, USA, AI, IA) are NOT in these lists. One list per voice language.
SHORT_WORDS = {
    "en": {"THE", "AND", "FOR", "BUT", "NOT", "NOR", "ARE", "WAS", "HAS", "HAD", "HOW", "WHY", "OUR", "HIS",
           "HER", "HIM", "SHE", "YOU", "ITS", "CAN", "GET", "GOT", "NEW", "BIG", "HIT", "TOP", "ONE", "TWO",
           "SIX", "TEN", "WIN", "WON", "ALL", "OUT", "NOW", "OFF", "DAY", "BOY", "MAN", "OLD", "RED", "HOT",
           "POP", "FAN", "SET", "SAY", "SEE", "LET", "YES", "WAY", "OF", "IN", "ON", "TO", "AT", "IS", "IT",
           "BE", "AS", "BY", "OR", "AN", "MY", "WE", "HE", "SO", "NO", "DO", "GO", "ME", "IF"},  # not UP: Uttar Pradesh
    "es": {"EL", "LA", "LOS", "LAS", "UN", "UNA", "DE", "DEL", "AL", "EN", "CON", "POR", "QUE", "SE", "SU",
           "SUS", "NO", "ES", "LO", "LE", "MÁS", "MAS", "SIN", "HOY", "YA", "MUY", "SI", "SÍ", "MI", "TU", "YO",
           "ESO", "ESA", "VA", "VAN", "FUE", "SON", "HAY"},
    "pt": {"OS", "AS", "DE", "DO", "DA", "DOS", "DAS", "EM", "NO", "NA", "NOS", "NAS", "UM", "UMA", "COM",
           "POR", "QUE", "SE", "SEU", "SUA", "AO", "AOS", "NÃO", "SÃO", "JÁ", "MEU", "TEM", "VAI", "SEM", "BOM",
           "TÁ", "ELE", "ELA", "FOI"},
    "id": {"DAN", "DI", "KE", "INI", "ITU", "ADA", "APA", "DIA", "AKU", "KAU", "TAK", "YA"},
    "vi": {"VÀ", "LÀ", "CÓ", "CỦA", "CHO", "VỚI", "KHI", "ĐÃ", "SẼ", "BỊ", "MỚI", "NÀY", "CÁC", "MỘT", "TỪ",
           "ĐI", "RA", "VỀ", "LẠI", "CÒN", "SAO", "GÌ", "ANH", "EM", "CÔ", "BÀ", "ÔNG", "HAY", "NHƯ", "ĐỂ",
           "TẠI", "SAU"},
    "de": {"DER", "DIE", "DAS", "UND", "IST", "MIT", "VON", "DEN", "DEM", "EIN", "AUF", "FÜR", "IM", "AM",
           "ZU", "ES", "ER"},
    "fr": {"LE", "LA", "LES", "DE", "DU", "DES", "UN", "UNE", "ET", "EN", "AU", "AUX", "EST", "SUR", "PAR",
           "QUI", "QUE", "IL"},
    "it": {"IL", "LO", "LA", "LE", "GLI", "DI", "DA", "IN", "CON", "SU", "PER", "UN", "UNA", "CHE", "NON",
           "DEL", "DEI"},
}
# A segment (sentence) is SHOUTING when it has >= 3 words of 2+ characters (any script: a
# Devanagari word counts, so a Hindi line with one Latin acronym never shouts) and at least
# this share of them is in capitals; then every capitals word of 2+ letters is Title-cased,
# except LETTER_ACRONYMS, words without a vowel and bracketed tokens.
SHOUT_SHARE = 0.6

def _caps_tokens(text: str):
    """(start, end, token) for runs that start with a letter: letters, combining marks
    (Devanagari vowel signs), digits, and an apostrophe followed by a letter ("PROJECT'S")."""
    i, n = 0, len(text)
    while i < n:
        if not text[i].isalpha():
            i += 1; continue
        j = i
        while j < n and (text[j].isalpha() or text[j].isdigit()
                         or unicodedata.category(text[j]).startswith("M")
                         or (text[j] == "'" and j + 1 < n and text[j + 1].isalpha())):
            j += 1
        yield i, j, text[i:j]
        i = j

def _segment_ids(text: str) -> list:
    """Segment number per character: a new segment starts after ". ", "! ", "? " or a newline."""
    ids, seg = [], 0
    for k, ch in enumerate(text):
        ids.append(seg)
        if ch == "\n" or (ch in ".!?" and k + 1 < len(text) and text[k + 1].isspace()):
            seg += 1
    return ids

def normalize_caps(text: str, lang: str = "en") -> str:
    """Title-case stray ALL-CAPS words (see SPEECH_NORMALIZE). Length-preserving.
    >= 4 letters: always; 2-3 letters: when the word is in SHORT_WORDS[lang] or its
    segment is shouting. Never: LETTER_ACRONYMS, no vowel, bracketed "(ELSA)"."""
    short = SHORT_WORDS.get(lang, set())
    toks = list(_caps_tokens(text))
    seg_of = _segment_ids(text)
    words, caps = {}, {}
    for i, j, tok in toks:
        word = tok.split("'")[0]
        if len(word) >= 2:
            sg = seg_of[i]
            words[sg] = words.get(sg, 0) + 1
            if word.isalpha() and word.upper() == word and word.lower() != word:
                caps[sg] = caps.get(sg, 0) + 1
    shouting = {sg for sg, c in words.items() if c >= 3 and caps.get(sg, 0) / c >= SHOUT_SHARE}
    out = list(text)
    for i, j, tok in toks:
        word = tok.split("'")[0]   # "PROJECT'S" is judged on "PROJECT"
        if not (len(word) >= 2 and word.isalpha() and word.upper() == word and word.lower() != word):
            continue
        # A token wrapped exactly in brackets is a ticker or acronym gloss: "(ELSA)", "(CBFC)".
        if i > 0 and text[i - 1] == "(" and j < len(text) and text[j] == ")":
            continue
        # The language's own short word wins over the global acronym set (es "UN" is "un").
        if word.upper() in short or (
                word.upper() not in LETTER_ACRONYMS and _has_vowel(word)
                and (len(word) >= 4 or seg_of[i] in shouting)):
            for k in range(i + 1, j):
                out[k] = text[k].lower() if len(text[k].lower()) == 1 else text[k]
    return "".join(out)

def _key_pattern(frm: str) -> str:
    start = r"(?<!\w)" if _re.match(r"\w", frm[0]) else ""
    end = r"(?!\w)" if _re.match(r"\w", frm[-1]) else ""
    return start + _re.escape(frm) + end

def _slug_lang(slug: str) -> str:
    """Voice language of a table key, derived from MANIFESTS / APPS (the SSOT)."""
    for m in MANIFESTS:
        if m["phonetics"] == slug:
            return m["lang"]
    for a in APPS:
        if a.get("phonetics") == slug:
            return a["lang"]
    return slug.rsplit("_", 1)[-1] if "_" in slug else "en"

def apply_phonetics(text: str, slug: str) -> str:
    if slug in SPEECH_NORMALIZE:
        text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'")
        text = normalize_caps(text, _slug_lang(slug))
        for frm, to in load_phonetics(slug):
            text = _re.sub(_key_pattern(frm), lambda _m, _to=to: _to, text, flags=_re.IGNORECASE)
        return text
    for frm, to in load_phonetics(slug):
        text = _re.sub(r"\b" + _re.escape(frm) + r"\b", to, text, flags=_re.IGNORECASE)
    return text

# ---------- R2 client ------------------------------------------------------

s3 = boto3.client(
    "s3",
    aws_access_key_id=R2_ACCESS_KEY,
    aws_secret_access_key=R2_SECRET_KEY,
    endpoint_url=R2_ENDPOINT,
    region_name="auto",
)

# ---------- Helpers --------------------------------------------------------

def article_key(article_id: str) -> str:
    h = hashlib.sha256(article_id.encode("utf-8")).hexdigest()[:32]
    return f"{h}.mp3"

def r2_exists(key: str) -> bool:
    try:
        s3.head_object(Bucket=R2_BUCKET, Key=key)
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return False
        raise

# Sep 24 2026 (r6) one-shot RE-VOICE. The workers now fold the em dash and drop edition
# tags in "source", and text_for drops tags from the spoken source, but an id already in
# R2 is never re-synthesized, so its MP3 still says the old name. The first pass of this
# code writes _retext/<tag>.json with its start time (the cutover); every later pass
# re-synthesizes, in place, any window item of RETEXT_APPS whose MP3 is OLDER than the
# cutover, up to RETEXT_MAX_PER_PASS per manifest. A re-voiced MP3 is newer than the
# cutover, so each id is redone once and the mode ends on its own; it is also switched
# off RETEXT_TTL_MS after the cutover, when every such id has left the window. A failed
# re-voice keeps the old audio and the item (it retries next pass), so a manifest can
# never shrink because of this mode.
RETEXT_TAG = "r6-2026-09-24"
RETEXT_APPS = {"anime", "kpop", "circuitly", "bollywood", "tickerly", "tropic"}
RETEXT_MAX_PER_PASS = 5   # Sep 24 2026: 30 made a pass take hours and starved fresh bakes
RETEXT_TTL_MS = 7 * 24 * 3600 * 1000   # 5/pass needs more passes; auto-terminates when done
_retext_cut: dict = {}
# Dec 24 2026: every one-time mode has a fixed last day, and past it the mode is over for good. The R2
# bucket deletes EVERY object 14 days after it was written (its rule "expire-old-news-audio", all
# prefixes), the _retext/ markers included. A missing marker read as "first pass of this mode", so the
# finished modes set a new cutover and ran again: r6 and r9 on Dec 17 2026, r7 and r8 on Dec 19, all of
# them a multiple of 14 days after their first start. A new mode needs its tag and last day here; a tag
# that is not listed never starts.
RETEXT_LAST_DAY = {
    "r6-2026-09-24": "2026-10-01",
    "r7-2026-09-26": "2026-10-03",
    "r8-2026-09-26": "2026-10-03",
    "r9-2026-10-08": "2026-10-15",
}

def retext_is_over(tag: str) -> bool:
    """True after the last day (UTC) of the mode [tag], whatever R2 holds."""
    last = RETEXT_LAST_DAY.get(tag)
    return last is None or time.strftime("%Y-%m-%d", time.gmtime()) > last

# Sep 26 2026 (r7, P1 pronunciation round): a TARGETED re-voice for the K-pop, tropic and
# anime manifests. The ids file lists, per manifest, the stories whose spoken text changes
# under the Sep 26 tables and apply_phonetics (generated from the live manifests at
# generated_ms). A window item of a listed manifest is redone once, after the r7 cutover,
# when it is listed OR its MP3 was baked after generated_ms (baked with the old rules
# before this change was deployed). Same per-pass budget, TTL and keep-old-audio rule.
RETEXT_TARGETED_TAG = "r7-2026-09-26"
RETEXT_TARGETED_FILE = "retext/r7-2026-09-26.json"
_targeted: list = []

def retext_targeted() -> dict:
    if not _targeted:
        try:
            with open(RETEXT_TARGETED_FILE, encoding="utf-8") as f:
                _targeted.append(json.load(f))
        except Exception as e:
            print(f"[retext] targeted list unavailable: {e}")
            _targeted.append({})
    return _targeted[0]

# Sep 26 2026 (r8, lane RV): a PRIORITY re-voice. The owner heard the OLD Sep 25 MP3s of the
# exact stories he had flagged (Tiffany, Karina): r7 re-voices 5 per manifest per pass in
# window order and yields on any 429, so a flagged story could wait days behind the bulk.
# retext/r8-2026-09-26.json lists {manifest, id, tier} entries:
#   tier 1 = owner-flagged. Re-voiced right after planning, BEFORE the fresh round-robin, up to
#            RETEXT_T1_MAX_PER_PASS stories per pass across all manifests;
#   tier 2 = stories whose spoken text changed (NX names, SX handles), then
#   tier 3 = r7 leftovers. Tier 2 and 3 (and tier 1 beyond its cap) run in the post-fresh,
#            429-free re-voice step at RETEXT_MAX_PER_PASS per manifest, ahead of r6/r7.
# An entry is done when its MP3 Last-Modified is at or after the r8 cutover (_retext/<tag>.json
# in R2, set by the first pass of this code, like r6/r7), or at or after its own done_after_ms
# when the file gives one. Ids no longer in the feed window are skipped; the TTL ends the mode.
# The 429 breaker stops tier 1 like every other synth.
RETEXT_PRIORITY_TAG = "r8-2026-09-26"
RETEXT_PRIORITY_FILE = "retext/r8-2026-09-26.json"
RETEXT_T1_MAX_PER_PASS = 10

# Oct 8 2026 (r9, r1007 BK): a SELF-SELECTING re-voice for the r1007 text rules (r1007_text). A story
# already in R2 keeps the audio it was baked with, while the manifest now stores its r1007 text, and
# the appning app plans the headline cut on that stored text. So every listed story (feed window or
# carry-forward) whose VOICED text differs between the pre-r1007 sanitize and sanitize_article is
# re-voiced once after the r9 cutover, through the r6/r7 machinery (revoice(): after the manifests
# are written, only in a pass without a gTTS 429, RETEXT_MAX_PER_PASS per manifest, a failure keeps
# the old audio). Stories whose change lies past the voiced snippet (a footer after 350 chars) are
# not selected. Oct 8 live manifests: 51 stories in 10 manifests. Ends on its own after RETEXT_TTL_MS.
RETEXT_R1007_TAG = "r9-2026-10-08"

def legacy_sanitize(article: dict) -> dict:
    """sanitize_article before r1007 (surrogates, code residue), to tell which voices change."""
    return without_code_residue({k: (fix_surrogates(v) if isinstance(v, str) else v) for k, v in article.items()})

def r1007_voice_changed(raw: dict) -> bool:
    """True when the r1007 text rules change what text_for voices for this (worker or stored) item."""
    return text_for(sanitize_article(raw)) != text_for(legacy_sanitize(raw))
_priority: list = []

def retext_priority() -> dict:
    if not _priority:
        try:
            with open(RETEXT_PRIORITY_FILE, encoding="utf-8") as f:
                _priority.append(json.load(f))
        except Exception as e:
            print(f"[retext] priority list unavailable: {e}")
            _priority.append({})
    return _priority[0]

# workflow_dispatch input retext_ids (comma list): a one-shot re-voice of exactly these ids,
# one pass, no loop, no fresh bakes, no manifest writes. See retext_ids_pass().
RETEXT_IDS = list(dict.fromkeys(s.strip() for s in os.environ.get("RETEXT_IDS", "").split(",") if s.strip()))

def retext_cutover_ms(tag: str = RETEXT_TAG) -> int | None:
    if tag in _retext_cut:
        return _retext_cut[tag]
    cut = None
    if retext_is_over(tag):   # no R2 read and no new marker
        _retext_cut[tag] = cut
        return cut
    key = f"_retext/{tag}.json"
    try:
        try:
            obj = s3.get_object(Bucket=R2_BUCKET, Key=key)
            cut = int(json.loads(obj["Body"].read().decode("utf-8"))["cutover_ms"])
        except ClientError as e:
            if e.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
                raise
            cut = int(time.time() * 1000)
            s3.put_object(Bucket=R2_BUCKET, Key=key, ContentType="application/json",
                          Body=json.dumps({"cutover_ms": cut}).encode("utf-8"))
            print(f"[retext] cutover set {cut}")
        if int(time.time() * 1000) - cut > RETEXT_TTL_MS:
            cut = None
    except Exception as e:
        print(f"[retext] disabled for this pass: {e}")
        cut = None
    _retext_cut[tag] = cut
    return cut

def r2_modified_ms(key: str) -> int | None:
    try:
        h = s3.head_object(Bucket=R2_BUCKET, Key=key)
        return int(h["LastModified"].timestamp() * 1000)
    except Exception:
        return None

def upload(key: str, data: bytes) -> None:
    s3.put_object(
        Bucket=R2_BUCKET,
        Key=key,
        Body=data,
        ContentType="audio/mpeg",
        # 30-day immutable cache. Article content is keyed by hash of article-id
        # so a re-bake will land on a different key; same key always = same audio.
        CacheControl="public, max-age=2592000, immutable",
    )

# ---------- r1010 N2-3: id-to-link collision guard (interim) ---------------
# The MP3 key is sha256(id)[:32] and the id is the worker's rss_<djb2_32(link)>, one global key space
# shared by every app and language, and the bucket keeps an MP3 for 14 days. When a NEW story's id equals an older
# story's id (a 32-bit hash collision), r2_exists() says "already baked" and the car would play the
# OLD story's audio under the new title. The id scheme stays (changing it needs an app change), so the
# baker keeps a bounded id -> link index in R2 and keeps a story whose id already maps to a DIFFERENT
# link out of the manifest (logged as COLLISION). The older story keeps its id and its audio.
ID_INDEX_KEY = "_index/ids.json"
ID_INDEX_MAX = 30_000          # newest-seen first; about 4 MB of JSON at the cap
ID_INDEX_LINK_MAX = 400        # stored link length cap (the compare uses the same cut)

class IdLinkIndex:
    """id -> [link, last seen day]. check() records a new id, refreshes a known one, and returns
    the stored link only when the id already maps to a different link."""

    def __init__(self, ids: dict | None = None, enabled: bool = True):
        self.ids: dict[str, list] = {}
        for k, v in (ids or {}).items():
            if isinstance(k, str) and isinstance(v, list) and len(v) == 2 and isinstance(v[0], str):
                self.ids[k] = [v[0], int(v[1] or 0)]
        self.enabled = enabled
        self.dirty = False

    def check(self, aid: str, link: str, day: int) -> str | None:
        link = (link or "").strip()[:ID_INDEX_LINK_MAX]
        if not self.enabled or not aid or not link:
            return None
        old = self.ids.get(aid)
        if old is None:
            self.ids[aid] = [link, day]
            self.dirty = True
            return None
        if old[0] != link:
            return old[0]
        if old[1] != day:
            old[1] = day
            self.dirty = True
        return None

    def to_json(self) -> bytes:
        if len(self.ids) > ID_INDEX_MAX:
            keep = sorted(self.ids.items(), key=lambda kv: kv[1][1], reverse=True)[:ID_INDEX_MAX]
            self.ids = dict(keep)
        return json.dumps({"v": 1, "ids": self.ids}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

_id_index: list = []   # lazily loaded once per pass

def id_index() -> IdLinkIndex:
    if _id_index:
        return _id_index[0]
    try:
        obj = s3.get_object(Bucket=R2_BUCKET, Key=ID_INDEX_KEY)
        idx = IdLinkIndex(json.loads(obj["Body"].read().decode("utf-8")).get("ids") or {})
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            idx = IdLinkIndex()
        else:   # never overwrite an index this pass could not read
            print(f"[index] id index unreadable ({e}); collision guard off for this pass")
            idx = IdLinkIndex(enabled=False)
    except Exception as e:
        print(f"[index] id index unreadable ({e}); collision guard off for this pass")
        idx = IdLinkIndex(enabled=False)
    _id_index.append(idx)
    return idx

def save_id_index() -> None:
    if not _id_index or not _id_index[0].enabled or not _id_index[0].dirty:
        return
    idx = _id_index[0]
    try:
        s3.put_object(Bucket=R2_BUCKET, Key=ID_INDEX_KEY, ContentType="application/json", Body=idx.to_json())
        idx.dirty = False
    except Exception as e:
        print(f"[index] id index write failed: {e}")

# Strip HTML tags + collapse whitespace before TTS so we don't speak markup.
_HTML_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

# Dec 24 2026: every named character code of HTML 4 (252 names) plus apos, the apps' HtmlEntities.kt.
# Until then clean_text knew four codes and decode_entities 73, and any other one ("&euro;", "&zwnj;",
# "&iquest;") was voiced and shown as raw text. Every kind of space is a plain space, the invisible ones
# are nothing, and what is no name of a character ("AT&T;", "&TEAM;") stays as written.
_ENTITY = {n: chr(c) for n, c in name2codepoint.items()}
_ENTITY.update({"nbsp": " ", "ensp": " ", "emsp": " ", "thinsp": " ", "apos": "'",
                "zwnj": "", "zwj": "", "lrm": "", "rlm": "", "shy": ""})
_ENTITY_DOUBLE = re.compile(r"&amp;(#[xX]?[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);")
_ENTITY_CODE = re.compile(r"&(?:#([0-9]{1,7}|[xX][0-9a-fA-F]{1,6})|([a-zA-Z][a-zA-Z0-9]{1,8}));")

def _entity_char(m: re.Match) -> str:
    raw = m.group(1)
    if raw is None:
        return _ENTITY.get(m.group(2), m.group(0))
    code = int(raw[1:], 16) if raw[0] in "xX" else int(raw)
    return chr(code) if 1 <= code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else m.group(0)

def clean_text(t: str) -> str:
    # Order, the same as BakedHeadlineCut.cleanText in the apps: tags out, "&amp;code;" to "&code;", numbers and names decoded in one pass, white space collapsed, ends trimmed.
    t = _HTML_RE.sub(" ", t or "")
    if "&" in t:
        t = _ENTITY_CODE.sub(_entity_char, _ENTITY_DOUBLE.sub(r"&\1;", t))
    return _WS_RE.sub(" ", t).strip()

# ---------- Social residue (Sep 26 2026, SX): the apps' SocialResidue.kt, mirrored ----------
# Owner, Sep 26 (Appning car, KPop Today): "LE SSERAFIM's Chaewon | @_chaechae_1/Instagram" was
# read aloud. "We also made a set of rules about reading the social ids, why did you do this
# again?" The Sep 23 rules covered tweet credits only. Rule: a raw social handle is never spoken.
# The worker feed carries photo and embed credits in summaries ("Name | @handle/Instagram",
# "View this post on Instagram A post shared by Name (@handle)", "Soompi (@soompi) September 21,
# 2026", "Reproducao/Instagram", instagram.com/p/... links, a lone "@handle"; counts from 7,203
# harvested summaries in R/reports/SX_report.md). strip_social_residue() runs the same rules in
# the same order as stripSocialResidue() in every news app (vectors pinned in
# tests/test_social_residue.py and in each app's SocialResidueTest), so the voiced text and the
# text the app shows and plans its headline cut on stay the same. Not here: the apps' and the
# workers' unserved-script rule, which needs the app's served scripts; the worker has already
# applied it to this feed. Kept: prose that names a platform ("posted on Instagram"), e-mail
# addresses, "@34" age markers. Word edges are spelled out ([A-Za-z0-9_] look-arounds, never \b):
# Python, ICU (device) and the JVM (app unit tests) disagree on \b next to a non-ASCII letter.
_SR_B0 = r"(?<![A-Za-z0-9_])"
_SR_B1 = r"(?![A-Za-z0-9_])"
_SR_PLAT = (r"(?:Instagram|IG|X|Twitter|TikTok|Tiktok|Weibo|Facebook|FB|Threads|YouTube|Youtube|Pinterest|Naver|"
            r"Weverse|Bluesky|Snapchat)")
_SR_PLATW = r"(?:Instagram|Twitter|TikTok|Tiktok|Weibo|Facebook|Threads|YouTube|Youtube|Pinterest|Naver|Weverse)"
_SR_H = (r"@(?=[A-Za-z0-9_.]*[A-Za-z])(?![A-Za-z0-9_.]*\.(?:com|net|org|edu|gov)(?![A-Za-z0-9_]))"
         r"[A-Za-z0-9_](?:[A-Za-z0-9_.]*[A-Za-z0-9_])?")
# A handle as a checker sees it (tools/social_handle_check.py): not the tail of an e-mail or URL.
SOCIAL_HANDLE_RE = re.compile(r"(?<![A-Za-z0-9_.@/])" + _SR_H)
_SR_SOCIAL_DOMAIN = (r"(?:www\.|m\.|mobile\.|vm\.)?(?:instagram\.com|instagr\.am|twitter\.com|x\.com|t\.co|tiktok\.com|"
                     r"threads\.net|threads\.com|facebook\.com|fb\.watch|weibo\.com|youtube\.com|youtu\.be|bsky\.app)"
                     r"/[^\s)\]]*")
_SR_SOCIAL_URL = r"(?:https?://" + _SR_SOCIAL_DOMAIN + r"|(?<![A-Za-z0-9_.-])" + _SR_SOCIAL_DOMAIN + r")"
_SR_MONTH = (r"(?:January|February|March|April|May|June|July|August|September|October|November|December|"
             r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)")
_SR_CREDIT_KW = (r"(?:[Pp]hotos?|PHOTOS?|[Ff]otos?|FOTOS?|[Ii]mages?|IMAGES?|[Ii]magem|[Ii]magen|[\u1ea2\u1ea3]nh|\u1ea2NH|"
                 r"[Nn]gu\u1ed3n|[Cc]redits?|[Cc]r[\u00e9e]ditos?|[Cc]r[\u00e9e]dit|[Ss]umber|[Ff]onte|[Ff]uente|[Qq]uelle|"
                 r"[Bb]ild|[Ss]ource)")
_SR_CREDIT_HEAD = (_SR_CREDIT_KW + r"(?:\s*[:\uff1a]|\s+(?:[Cc]redits?|[Cc]ourtesy(?:\s+of)?|by|oleh|de|via|[Cc]r\.)"
                   r"(?:\s*[:\uff1a])?)")
_SR_CRED = (r"(?:" + _SR_H + r"(?:\s*/\s*" + _SR_PLAT + _SR_B1 + r")?|" + _SR_PLAT + r"\s*/\s*" + _SR_H + r"|" + _SR_PLATW +
            r"(?!\s+(?:Music|Shorts|Premium|Originals|TV|Live|Reels|Stories)" + _SR_B1 + r"))")
_SR_RULES_1 = [
    # "Instagram: @handle", "X (Japan): @handle", "Official X (Twitter): x.com/handle"
    re.compile(r"(?:" + _SR_B0 + r"Official\s+)?" + _SR_B0 + _SR_PLAT + r"(?:\s*\([^()\n]{1,24}\))?\s*[:\uff1a]\s*(?:" +
               _SR_H + r"|" + _SR_SOCIAL_URL + r")"),
    # instagram.com/p/..., x.com/..., t.co/..., youtu.be/... (pic.twitter is the Sep 23 rule)
    re.compile(_SR_SOCIAL_URL),
    # embed boilerplate, per served language
    re.compile(r"View this post on (?:Instagram|TikTok|Threads|X|Twitter|Facebook|YouTube)|View on (?:Threads|Instagram)|"
               r"Lihat postingan ini di Instagram|Ver esta publicaci[\u00f3o]n en Instagram|"
               r"Ver (?:essa|esta) (?:publica[\u00e7c][\u00e3a]o|foto) no Instagram|Voir cette publication sur Instagram|"
               r"Diesen Beitrag auf Instagram ansehen|Visualizza questo post su Instagram|"
               r"Xem b\u00e0i vi\u1ebft n\u00e0y tr\u00ean Instagram"),
    re.compile(r"(?:A (?:post|photo|video) (?:shared|posted) by|Sebuah kiriman dibagikan oleh|"
               r"Una publicaci[\u00f3o]n compartida (?:por|de)|Uma publica[\u00e7c][\u00e3a]o compartilhada por|"
               r"Um post compartilhado por|Une publication partag[\u00e9e]e par|Ein Beitrag geteilt von|"
               r"Un post condiviso da|B\u00e0i vi\u1ebft do)"
               r"(?:\s*[^()\n@]{0,60}?\s*\(\s*" + _SR_H + r"\s*\)|\s*" + _SR_H + r")?(?:\s+chia s\u1ebb)?"),
    re.compile(_SR_B0 + r"Post by\s+" + _SR_H),
    # a tweet credit that lost its dash: "Soompi (@soompi) September 21, 2026"
    re.compile(r"(?:[A-Z0-9][^\s()]*\s+){0,4}\(\s*" + _SR_H + r"\s*\)\s+" + _SR_MONTH + r"\.?\s+\d{1,2},\s+\d{4}"),
    # "Follow NCT WISH: TikTok | X | Instagram | YouTube"
    re.compile(r"(?:" + _SR_B0 + r"(?:Follow|FOLLOW|Siga|Sigue|Ikuti|Suivez|Folgt)\s+[^|\n:]{0,40}?:?\s*)?(?:" + _SR_PLATW +
               r"|X)(?:\s*\|\s*(?:" + _SR_PLATW + r"|X|Spotify|Apple Music|Website|Tickets)" + _SR_B1 + r")+(?:\s*\|)?"),
]
# A photo caption credit at a sentence start goes with its caption: "LE SSERAFIM's Chaewon | @_chaechae_1/Instagram"
_SR_CAPTION = re.compile(r"(^|[.!?\u2026\"\u201d\u2019)\]]\s+)(?:[^.!?|\n]{1,60}?\s+)?\|\s*" + _SR_CRED +
                         r"(?:\s*\|\s*" + _SR_CRED + r")*(?=\s|$)")
_SR_RULES_2 = [
    # the same credit mid-sentence: only the credit goes
    re.compile(r"\s*\|\s*" + _SR_CRED + r"(?:\s*\|\s*" + _SR_CRED + r")*(?=\s|$)"),
    # "(Foto: Instagram/@handle)", "(Imagem: Reproducao/YouTube/...)", "(Anh: @handle)"
    re.compile(r"\(\s*" + _SR_CREDIT_HEAD + r"[^()\n]{0,60}?(?:" + _SR_H + r"|" + _SR_B0 + _SR_PLAT + _SR_B1 +
               r")[^()\n]{0,60}\)"),
    # "Foto: Instagram/@handle", "Photo: @handle", "Anh: @handle"
    re.compile(_SR_B0 + _SR_CREDIT_HEAD + r"\s*(?:(?:[Dd]ok\.?\s*)?" + _SR_PLAT + r"\s*[/:]?\s*)?" + _SR_H + r"(?:\s*/\s*" +
               _SR_PLAT + _SR_B1 + r")?"),
    # "Foto: Instagram", "Source: X"
    re.compile(_SR_B0 + _SR_CREDIT_KW + r"\s*[:\uff1a]\s*(?:[Dd]ok\.?\s*)?" + _SR_PLAT + r"(?=[\s.,;)]|$)"),
    # "Reproducao/Instagram/Roberta Miranda", "Reproducao/TikTok"
    re.compile(_SR_B0 + r"(?:Reprodu[\u00e7c][\u00e3a]o|REPRODU[\u00c7C][\u00c3A]O|Divulga[\u00e7c][\u00e3a]o|"
               r"DIVULGA[\u00c7C][\u00c3A]O|Reproducci[\u00f3o]n|Captura(?: de tela| de pantalla)?|Screenshot|"
               r"Tangkapan layar)\s*/\s*" + _SR_PLAT + _SR_B1 +
               r"(?:\s*/\s*(?:[A-Z\u00c0-\u00dd][^\s/()]*(?:\s+[A-Z\u00c0-\u00dd][^\s/()]{2,})?|[^\s/()]+))?"),
    # "@handle/Instagram", "Instagram/@handle"
    re.compile(_SR_H + r"\s*/\s*" + _SR_PLAT + _SR_B1 + r"|" + _SR_B0 + _SR_PLAT + r"\s*/\s*" + _SR_H),
    # "(@handle)", "(via @handle)", "(Instagram @handle)"
    re.compile(r"\(\s*(?:(?:via|" + _SR_PLAT + r")\s*:?\s*)?" + _SR_H + r"(?:\s*/\s*" + _SR_PLAT + _SR_B1 + r")?\s*\)"),
    re.compile(_SR_B0 + r"[Vv]ia\s+" + _SR_H),
    # any handle left, with the run it heads: "@a, @b and @c"
    re.compile(r"(?<![A-Za-z0-9_.@/])" + _SR_H + r"(?:(?:\s*,\s*|\s+(?:(?:and|&|e|y|et|und|dan|v\u00e0|ou|o)\s+)?)" +
               _SR_H + r")*"),
]
# Tidy, only when a social rule removed something (clean text keeps its exact form).
_SR_TIDY = [
    (re.compile(r"[(\[]\s*[,.;:/|&-]*\s*[)\]]"), " "),
    (re.compile(r"\s+"), " "),
    (re.compile(r"\s*\|\s*(?=\||$)|^\s*\|\s*"), " "),
    (re.compile(r"([,;:])(?:\s*[,;:])+"), r"\1"),
    (re.compile(r"[,;:]\s*(?=[.!?])"), ""),
    (re.compile(r"^[\s,;:|/-]+"), ""),
]
# The Sep 23 rules (the apps' and workers' first version): pic.twitter tokens, dashed tweet credits,
# "[#label]" tags and hashtag-only runs.
_SR_PIC_TWITTER = re.compile(r"(?:https?://)?pic\.twitter(?:\.com)?(?:/\S*)?\.?", re.I)
_SR_TWEET_CREDIT = re.compile(r"\s[\u2014\u2013-]\s*(?:[^()\n@]{1,60}\s)?\(?@\w{1,15}\)?(?:\s*\(?(?:[A-Z][a-z]{2,8}\.? "
                              r"\d{1,2}(?:, \d{4})?|\d{1,2}/\d{1,2}/\d{2,4})\)?)?")
_SR_BRACKET_HASHTAG = re.compile(r"\[#[^\]\n]{1,40}\]")
_SR_HASHTAG_RUN = re.compile(r"(?:#\w+[\s,]*){2,}")
_SR_SPACE_BEFORE_PUNCT = re.compile(r"\s+([.,;:!?])")
# r1005 (Oct 2 2026, owed since Sep 26): a SINGLE hashtag before a letter-led tag is read as a word: the
# "#" goes and a CamelCase tag is split ("#SongYuqi" -> "Song Yuqi", "#BTS" -> "BTS"); "#1" is kept, and
# "C#", "&#38;" or "page#top" are not tags (a letter, digit, "_", "&" or "#" before the "#"). The split is a
# character walk, not a regex, so Python and the apps (SocialResidue.kt splitHashtagWords) agree exactly.
_SR_HASHTAG_ONE = re.compile(r"(?<![A-Za-z0-9_&#])#([^\W\d_]\w*)")
# r1005: the Google News cluster footer ("<Publisher> See more headlines and perspectives on Google News"), every
# served-language shape seen in the live headline feeds (Oct 2 2026), plus the older "View Full Coverage" line.
# A space in a footer also matches a no-break space (fr/es carry "Google\u00a0Noticias").
_SR_GN_FOOTERS = (
    "See more headlines and perspectives on Google News", "See more headlines & perspectives on Google News",
    "View Full Coverage on Google News", "View full coverage on Google News",
    "Weitere Schlagzeilen und Meinungen in Google News",
    "Ver m\u00e1s titulares y perspectivas en Google News", "Ver m\u00e1s t\u00edtulos y perspectivas en Google Noticias",
    "Veja mais manchetes e perspectivas no Google Not\u00edcias", "Ver mais cabe\u00e7alhos e perspetivas no Google Not\u00edcias",
    "Voir plus de titres et de points de vue sur Google Actualit\u00e9s",
    "Visualizza altri titoli e punti di vista su Google News",
    "Lihat judul & perspektif lainnya di Google Berita",
    "Xem th\u00eam ti\u00eau \u0111\u1ec1 v\u00e0 g\u00f3c nh\u00ecn kh\u00e1c tr\u00ean Google Tin t\u1ee9c",
    "Google \u0938\u092e\u093e\u091a\u093e\u0930 \u092a\u0930 \u091c\u093c\u094d\u092f\u093e\u0926\u093e "
    "\u0939\u0947\u0921\u0932\u093e\u0907\u0928 \u0914\u0930 \u0909\u0928\u0915\u0947 \u092c\u093e\u0930\u0947 "
    "\u092e\u0947\u0902 \u0935\u093f\u0936\u0947\u0937\u091c\u094d\u091e\u094b\u0902 \u0915\u0940 "
    "\u0930\u093e\u092f \u0926\u0947\u0916\u0947\u0902",
)
_SR_GN_FOOTER = re.compile("(?:" + "|".join(re.escape(f).replace(r"\ ", r"[\s\u00a0]+") for f in _SR_GN_FOOTERS)
                           + r")\.?")


def split_hashtag_words(tag: str) -> str:
    """"SongYuqi" -> "Song Yuqi", "BTSArmy" -> "BTS Army", "K_pop" -> "K pop"; the apps' splitHashtagWords."""
    out = []
    n = len(tag)
    for i, c in enumerate(tag):
        if c == "_":
            out.append(" ")
            continue
        if i > 0 and c.isupper():
            p = tag[i - 1]
            if p.islower() or (p.isupper() and i + 1 < n and tag[i + 1].islower()):
                out.append(" ")
        out.append(c)
    return "".join(out).strip()

# r1019 N2-18: a single title hashtag that is a name in the app's search dictionary keeps its case
# ("#NewJeans" -> "NewJeans", "#iKON" -> "iKON"); any other tag is split as before ("#SongYuqi" ->
# "Song Yuqi"). hashtag_keep.json holds each app's dictionary terms, lower-cased, keyed by the app prefix
# of the phonetics key (kpop_en -> kpop). It is GENERATED from the apps' data/SearchDictionary.kt (the
# apps' HASHTAG_KEEP_LOWER source) by tools/sync_hashtag_keep.py; never edit it by hand.
def _load_hashtag_keep() -> dict:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hashtag_keep.json")
    with open(path, encoding="utf-8") as fh:
        return {k: frozenset(v) for k, v in json.load(fh).items()}

HASHTAG_KEEP = _load_hashtag_keep()

def hashtag_keep_for(key: str) -> frozenset:
    """The keep set for a phonetics key or app slug ("kpop_en", "bollywood_hi", "hype"); empty when unknown."""
    return HASHTAG_KEEP.get((key or "").split("_")[0], frozenset())

def split_single_hashtags(text: str, app: str = "") -> str:
    """r1010 N2-7: only the single-hashtag step of strip_social_residue ("#SongYuqi returns" -> "Song Yuqi
    returns"), for a TITLE: the rest of the social strip is summary-only. The apps run the same step on
    titles (splitTitleHashtags at parse time and in the manifest map). r1019 N2-18: [app] (a phonetics
    key or slug) selects the dictionary keep list, as the apps' HASHTAG_KEEP_LOWER does."""
    if not text or "#" not in text:
        return text
    keep = hashtag_keep_for(app)
    return _SR_HASHTAG_ONE.sub(
        lambda m: m.group(1) if m.group(1).lower() in keep else split_hashtag_words(m.group(1)), text)

def strip_social_handles(t: str) -> str:
    """The Sep 26 handle, photo-credit and embed rules; clean text comes back unchanged."""
    s = t
    for rx in _SR_RULES_1:
        s = rx.sub(" ", s)
    s = _SR_CAPTION.sub(lambda m: m.group(1) or " ", s)
    for rx in _SR_RULES_2:
        s = rx.sub(" ", s)
    if s == t:
        return t
    for rx, rep in _SR_TIDY:
        s = rx.sub(rep, s)
    return s

# r1019 D-5: a bare http/https URL token (with any trailing punctuation) is never voiced (Koreaboo:
# "... https://storage.googleapis.com/koreaboo-cdn/2026/10/Choa-1."). After the social rules, as in the apps'
# SocialResidue.kt BARE_URL_REGEX.
_SR_BARE_URL = re.compile(r"(?<![A-Za-z0-9_/])https?://[^\s\u0085\u00a0\u1680\u2000-\u200b\u2028\u2029\u202f\u205f\u3000]+", re.IGNORECASE)

def strip_social_residue(text: str) -> str:
    """stripSocialResidue() of the apps, minus the unserved-script rule (see the block note)."""
    if not text or not text.strip():
        return text
    t = _SR_GN_FOOTER.sub(" ", text)
    t = _SR_TWEET_CREDIT.sub(" ", _SR_PIC_TWITTER.sub(" ", t))
    t = strip_social_handles(t)
    t = _SR_BARE_URL.sub(" ", t)
    t = _SR_HASHTAG_RUN.sub(" ", _SR_BRACKET_HASHTAG.sub(" ", t))
    t = _SR_HASHTAG_ONE.sub(lambda m: split_hashtag_words(m.group(1)), t)
    return _SR_SPACE_BEFORE_PUNCT.sub(r"\1", _WS_RE.sub(" ", t)).strip()

# r1027 (Oct 27 2026, kpop_pt headline "... @ILLITBrazil"): a social handle inside a TITLE is never voiced.
# Only the handle step runs on a title (the caption, embed and credit rules stay summary-only): every handle
# goes, with the "@a, @b and @c" run it heads, then an emptied bracket and a separator left at either end.
# E-mail addresses, "@34" and a bare "@" stay. The apps' stripTitleHandles (SocialResidue.kt) is the same rule,
# applied at RSS parse, in the manifest map and on the disk prime, so the car row, the phone card and the MP3
# say the same title (the appning headline cut keys on it). Shared vectors: tests/test_social_residue.py
# TITLE_VECTORS, generated from the app repo's _catalog_state/tools/title_handle_vectors.json.
_TITLE_HANDLE_RUN = re.compile(r"(?<![A-Za-z0-9_.@/])" + _SR_H +
                               r"(?:(?:\s*,\s*|\s+(?:(?:and|&|e|y|et|und|dan|v\u00e0|ou|o)\s+)?)" + _SR_H + r")*")
_TITLE_TIDY = [
    (re.compile(r"[(\[]\s*[)\]]"), " "),
    (re.compile(r"\s+"), " "),
    (re.compile(r"([,;:])(?:\s*[,;:])+"), r"\1"),
    (re.compile(r"(?:\s*[|:;,(\[\u2013\u2014-])+\s*$"), ""),
    (re.compile(r"^\s*[|:;,)\]\u2013\u2014-]+\s*"), ""),
]

def strip_title_handles(title: str) -> str:
    """A title without its social handles; a clean title comes back unchanged (the same object)."""
    if not title or "@" not in title:
        return title
    s = _TITLE_HANDLE_RUN.sub(" ", title)
    if s == title:
        return title
    for rx, rep in _TITLE_TIDY:
        s = rx.sub(rep, s)
    return _SR_SPACE_BEFORE_PUNCT.sub(r"\1", s).strip()

# ---------- Code residue (Sep 26 2026, JS) -----------------------------------------------------
# Ear test, circuitly_de rss_1l6c716 (PC-Welt, baked 2026-09-26T09:01:59Z): after the headline the
# car read about 40 s of JavaScript ("function, document, querySelector, Raute sticky promo block").
# PC-Welt's RSS description opens with an affiliate "sticky promo block": a <div> and a <script>
# click handler. Every worker's stripHtml drops the tags but keeps the text between <script> and
# </script>, so the feed summary is the promo line followed by the code, cut at 600 chars. Money
# Times (tickerly_pt) carries a TradingView chart widget the same way
# ('new TradingView.MediumWidget( { "customer": ...').
# Rule: a code run in a SUMMARY is never voiced. A run starts at a code signature (_CR_START) and
# ends where its brackets close, at a ";" outside brackets, or at the end of a truncated summary.
# When what is left is shorter than MIN_SUMMARY_CHARS the summary is dropped and the story reads
# the headline only (the apps' short-content gate, Article.MIN_SUMMARY_CHARS). The TITLE is never
# touched by this rule: the appning headline cut counts the title's gTTS chunks.
# The manifest stores the summary without the run (sanitize_article, write_manifest), so the
# appning app shows the same text and plans its cut on it (BakedHeadlineCut.bakedText counts the
# summary's chunks; a manifest summary longer than the voiced one moves the cut EARLY, into the
# title). Clean text comes back unchanged (the same object), so no other story changes.
MIN_SUMMARY_CHARS = 40
_CR_ID = r"[A-Za-z_$][A-Za-z0-9_$]*"
_CR_B0 = r"(?<![A-Za-z0-9_$.])"
_CR_ELEMENT = re.compile(r"<(script|style|noscript)(?![A-Za-z0-9_-])[^>]*>.*?(?:</\1\s*>|$)", re.I | re.S)
# Code signatures, each seen in a real feed summary (tests/test_code_residue.py): PC-Welt and Macwelt
# "(function () { document.querySelector(", ifun.de "function open_amazon(link) {", Tecnoblog
# "if(typeof handle_redirect!=='function'){", Money Times "new TradingView.MediumWidget( {", Benzinga
# "hbspt.forms.create({", "(form, res) => {", "window.LOAD_MODULE_LAYOUT = true;", ".mob-button {
# margin", ECO "a.ai-bold {font-weight", "var aiShowDebug=", Xataka / Kiplinger / El Comercio JSON
# ('{"videoId":', '{"source":', '{"@graph":'), Canaltech "{{WHATSAPP_CHANNEL}}".
_CR_START = re.compile(
    r"\(\s*function\s*\("                                                          # (function () {
    r"|" + _CR_B0 + r"function(?:\s+" + _CR_ID + r")?\s*\([^()]{0,80}\)\s*\{"        # function f(e) {
    r"|" + _CR_B0 + r"new\s+" + _CR_ID + r"(?:\." + _CR_ID + r")*\s*\(\s*[{\[]"       # new A.B( {
    r"|" + _CR_B0 + _CR_ID + r"(?:\." + _CR_ID + r")+\s*\(\s*(?:[{\[]|function(?![A-Za-z0-9_$]))"  # a.b.c({
    r"|" + _CR_B0 + r"(?:document|window|localStorage|sessionStorage|navigator|console)\."
    + _CR_ID + r"\s*(?:[(=\[]|\.[A-Za-z_$]|$)"                                        # document.x(
    r"|" + _CR_B0 + r"(?:var|let|const)\s+" + _CR_ID + r"\s*=(?!=)"                  # const debug =
    r"|" + _CR_B0 + r"(?:dataLayer|googletag|gtag|fbq|_taboola|adsbygoogle|jQuery)\s*(?:[(=\[]|\.[A-Za-z_$])"
    r"|" + _CR_B0 + r"(?:if|for|while|switch|catch)\s*\([^{}]{0,200}\)\s*\{"         # if (x) {
    r"|" + _CR_B0 + r"(?:else|try|finally)(?:\s+if\s*\([^{}]{0,200}\))?\s*\{"        # else {
    r"|\(\s*(?:" + _CR_ID + r"\s*(?:,\s*" + _CR_ID + r"\s*)*)?\)\s*=>"                 # (form, res) =>
    r"|\{\s*\"[^\"\n]{1,40}\"\s*:"                                                  # {"customer": (JSON)
    r"|\{\{\s*[A-Za-z_][A-Za-z0-9_.]{0,60}\s*\}\}"                                   # {{WHATSAPP_CHANNEL}}
    r"|@media\s*[^{}\s][^{}]{0,120}\{"                                              # @media (...) {
    r"|(?<![A-Za-z0-9_.#-])(?:[A-Za-z][A-Za-z0-9]*)?(?:[.#][A-Za-z_][A-Za-z0-9_-]*)+"
    r"(?:\s*[>+~]?\s*[A-Za-z][A-Za-z0-9]{0,10}(?:[.#][A-Za-z_][A-Za-z0-9_-]*)*){0,3}"
    r"(?::{1,2}[A-Za-z-]+)?\s*\{\s*[A-Za-z-]+\s*:"                                  # #x p {height:
)
_CR_TAIL = re.compile(r"(?:\s*\(\s*\))?\s*;?")

def _code_run_end(s: str, i: int) -> int:
    """End of the code run that starts at s[i]: where its brackets close (plus a trailing "();"),
    a ";" outside brackets, or the end of the text (a truncated summary)."""
    depth, opened, quote, j, n = 0, False, "", i, len(s)
    while j < n:
        c = s[j]
        if quote:
            if c == "\\":
                j += 2
                continue
            if c == quote:
                quote = ""
        elif c in "\"'`":
            quote = c
        elif c in "([{":
            depth += 1
            opened = opened or c == "{"
        elif c in ")]}":
            depth -= 1
            if depth < 0 or (depth == 0 and opened):
                return _CR_TAIL.match(s, j + 1).end()
        elif c == ";" and depth == 0:
            return j + 1
        j += 1
    return n

def strip_code_residue(text: str) -> str:
    """The summary without script/style elements or plain-text code runs; "" when what is left is
    shorter than MIN_SUMMARY_CHARS. Text without code comes back unchanged."""
    if not text or not text.strip():
        return text
    t = _CR_ELEMENT.sub(" ", text)
    cut = t != text
    out, pos = [], 0
    while True:
        m = _CR_START.search(t, pos)
        if not m:
            break
        out.append(t[pos:m.start()])
        pos = max(_code_run_end(t, m.start()), m.end())
        cut = True
    if not cut:
        return text
    out.append(t[pos:])
    # Join the prose pieces; only the seams are tidied ("text {code} ." reads "text."), never the prose.
    s = ""
    for piece in out:
        p = _WS_RE.sub(" ", piece).strip()
        if p:
            s = p if not s else (s + p if p[0] in ".,;:!?" else s + " " + p)
    return s if len(s) >= MIN_SUMMARY_CHARS else ""

def has_code_residue(text: str) -> bool:
    """A checker's view (tools/code_residue_check.py): the summary holds a code run or element."""
    return bool(text) and strip_code_residue(text) != text

def without_code_residue(article: dict) -> dict:
    """The article with its summary through strip_code_residue; the same dict when it is clean."""
    s = article.get("summary")
    if not isinstance(s, str):
        return article
    c = strip_code_residue(s)
    return article if c == s else {**article, "summary": c}

# Worker feed JSON can carry LONE UTF-16 surrogate halves: some publishers encode
# an emoji as two HTML numeric entities (&#55358;&#56596;), the JS worker passes them
# through as "\ud83e"-style escapes (JS strings tolerate WTF-16), and Python's
# json.loads accepts them — but a later .encode("utf-8") REFUSES ("surrogates not
# allowed"). That killed the whole Jul 2 2026 run at the circuitly_pt manifest write
# (and silently skipped every manifest after it). Repair adjacent halves back into
# the real emoji and drop truly lone halves at INGEST, so neither gTTS nor
# write_manifest ever sees one.
def fix_surrogates(s: str) -> str:
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        # utf-16 surrogatepass re-joins a high+low pair into the real code point;
        # errors="ignore" drops any half that has no partner.
        return s.encode("utf-16", "surrogatepass").decode("utf-16", "ignore")

# ---------- r1007 feed-quality rules (Oct 8 2026, lane BK): the news apps' FeedQuality.kt ----------
# The 8 news apps (r1007 NS lane, App Market Submission commits 860c1149 .. e5684dc0) clean text and
# drop rows on the phone and on the appning manifest that this baker still voiced. The rules below
# mirror the apps' code line for line (data/network/FeedQuality.kt, util/TextUtils.kt decodeEntities,
# data/model/Article.kt stripPublisherSuffixOnce), pinned by the apps' own test vectors in
# tests/test_feed_quality.py.
# TEXT rules run at ingest (sanitize_article), so the manifest STORES what is voiced: the appning app
# shows the stored title and summary and plans its headline cut on them (BakedHeadlineCut.planFor
# reads the manifest's title and summary), so a rule applied to the voice only would move the cut.
#   decode_entities           TextUtils.decodeEntities: "&amp;apos;" is one entity (BAKER-2)
#   strip_posted_first_footer FeedQuality.stripPostedFirstFooter (BAKER-1)
#   repair_cut_headline       FeedQuality.repairCutHeadline: a 105-char TOI title ends at a word (BAKER-6)
#   strip_outlet_suffix       the exact-match passes of Article.stripPublisherSuffix (BAKER-6)
# ROW rules (BAKER-4) run in plan_manifest: a row the device drops is never baked or listed.
#   is_low_value_story, is_profane_title: dropped from the window and the carry-forward;
#   dedupe_near_duplicates: a story's second copy is not baked (see plan_manifest).
# Token scans instead of regex where the apps scan; "letter or digit" is the JVM's Character
# definition (letters and decimal digits), lower-casing is per character, as in Kotlin.
_FQ_LD = frozenset(("Lu", "Ll", "Lt", "Lm", "Lo", "Nd"))

def _fq_ld(c: str) -> bool:
    return unicodedata.category(c) in _FQ_LD

def _fq_low(c: str) -> str:
    lc = c.lower()
    return lc if len(lc) == 1 else lc[0]

def _fq_digits(w: str) -> bool:
    return bool(w) and all(unicodedata.category(c) == "Nd" for c in w)

def fq_tokens(s: str) -> list:
    """FeedQuality.tokensOf: lower-case letter/digit runs."""
    out, cur = [], []
    for c in s:
        if _fq_ld(c):
            cur.append(_fq_low(c))
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return out

# -- BAKER-2: TextUtils.decodeEntities (the apps' one entity decoder) --
# Dec 24 2026: a name can hold digits (frac12, sup2), "&#X27;" counts as a number, and a name in neither
# list below is looked up in _ENTITY (see clean_text), as the apps do.
_DE_NUMERIC = re.compile(r"&#([xX]?[0-9a-fA-F]+);")
_DE_NAMED = re.compile(r"&([a-zA-Z][a-zA-Z0-9]{1,8});")
_DE_INVISIBLES = re.compile("[​-‍  ﻿]")
_DE_LATIN1 = {
    "aacute": "á", "agrave": "à", "acirc": "â", "atilde": "ã", "auml": "ä", "aring": "å",
    "aelig": "æ", "ccedil": "ç", "eacute": "é", "egrave": "è", "ecirc": "ê", "euml": "ë",
    "iacute": "í", "igrave": "ì", "icirc": "î", "iuml": "ï", "ntilde": "ñ", "oacute": "ó",
    "ograve": "ò", "ocirc": "ô", "otilde": "õ", "ouml": "ö", "oslash": "ø", "uacute": "ú",
    "ugrave": "ù", "ucirc": "û", "uuml": "ü", "yacute": "ý", "yuml": "ÿ", "szlig": "ß",
    "Aacute": "Á", "Agrave": "À", "Acirc": "Â", "Atilde": "Ã", "Auml": "Ä", "Aring": "Å",
    "AElig": "Æ", "Ccedil": "Ç", "Eacute": "É", "Egrave": "È", "Ecirc": "Ê", "Euml": "Ë",
    "Iacute": "Í", "Igrave": "Ì", "Icirc": "Î", "Iuml": "Ï", "Ntilde": "Ñ", "Oacute": "Ó",
    "Ograve": "Ò", "Ocirc": "Ô", "Otilde": "Õ", "Ouml": "Ö", "Oslash": "Ø", "Uacute": "Ú",
    "Ugrave": "Ù", "Ucirc": "Û", "Uuml": "Ü", "Yacute": "Ý", "laquo": "«", "raquo": "»",
}
_DE_BASIC = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": " ", "hellip": "...",
             "mdash": ", ", "ndash": ", ", "lsquo": "'", "rsquo": "'", "ldquo": '"', "rdquo": '"',
             "sbquo": "'", "bdquo": '"'}

def _de_numeric(m: re.Match) -> str:
    raw = m.group(1)
    try:
        code = int(raw[1:], 16) if raw[:1] in ("x", "X") else int(raw)
    except ValueError:
        return ""
    # A surrogate code point alone is not text (Kotlin would make a lone UTF-16 half).
    if not 1 <= code <= 0x10FFFF or 0xD800 <= code <= 0xDFFF:
        return ""
    return chr(code)

def _de_named(m: re.Match) -> str:
    name = m.group(1)
    return _DE_LATIN1.get(name) or _DE_BASIC.get(name.lower()) or _ENTITY.get(name, m.group(0))

def decode_entities(text: str) -> str:
    """TextUtils.decodeEntities: a double-encoded entity ("&amp;apos;", VietnamNet titles) is one
    entity; numeric and named entities decode; an unknown name stays as written; invisibles go."""
    if not text:
        return text
    out = text
    if "&amp;" in out:
        out = _ENTITY_DOUBLE.sub(r"&\1;", out)
    out = _DE_NUMERIC.sub(_de_numeric, out)
    out = _DE_NAMED.sub(_de_named, out)
    return _DE_INVISIBLES.sub("", out)

# -- BAKER-1: FeedQuality.stripPostedFirstFooter --
_POSTED_FIRST_FOOTER = re.compile(
    r"(?:\bThe post\b.{1,300}?\bappeared first(?: on\b|\s*$)"
    r"|\bLa entrada\b.{1,300}?\bse public[oó] primero en\b"
    r"|\bO post\b.{1,300}?\bapareceu primeiro em\b"
    r"|\bDer Beitrag\b.{1,300}?\berschien zuerst auf\b"
    r"|\bL['’]article\b.{1,300}?\best apparu en premier sur\b"
    r"|\bL['’]articolo\b.{1,300}?\b(?:sembra essere il primo su|proviene da)\b"
    r"|\bB[àa]i vi[ếe]t\b.{1,300}?\bxu[ấa]t hi[ệe]n [đd][ầa]u ti[êe]n t[ạa]i\b)"
    r"(?:[^.!?]|\.(?=[A-Za-z])){0,80}[.!?]?(?:\s*Visit [^.!?]{1,80}? to get more [^.!?]{0,80}[.!?]?)?",
    re.IGNORECASE,
)
_FOOTER_CUES = ("appeared first", "primero en", "primeiro em", "zuerst auf", "en premier sur",
                "il primo su", "proviene da", "u tiên t")

def strip_posted_first_footer(text: str) -> str:
    """WordPress "The post ... appeared first on <site>." footers (en/es/pt/de/fr/it/vi) and Benzinga's
    "Visit <site> to get more ..." line: syndication boilerplate, never article text."""
    if not text:
        return text
    low = text.lower()
    if not any(c in low for c in _FOOTER_CUES):
        return text
    return _POSTED_FIRST_FOOTER.sub(" ", text).strip()

# -- BAKER-6: FeedQuality.repairCutHeadline (Times of India titles cut at 105 chars mid-word) --
TOI_TITLE_CUT = 105

def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2

def repair_cut_headline(title: str, publisher: str | None) -> str:
    """A TOI headline the site cut at 105 characters mid-word ends at its last whole word with "...";
    every other title comes back unchanged. Lengths are the app's (UTF-16 units)."""
    pub = (publisher or "").strip()
    if "timesofindia" not in "".join(c for c in pub.lower() if _fq_ld(c)):
        return title
    suffix = " - " + pub if title.endswith(" - " + pub) else ""
    head = title[:len(title) - len(suffix)] if suffix else title
    if _utf16_len(head) != TOI_TITLE_CUT or not _fq_ld(head[-1]):
        return title
    cut = head.rfind(" ")
    if cut < 0 or _utf16_len(head[:cut]) < 60:
        return title
    return head[:cut].rstrip(",;:- ") + "..." + suffix

# -- BAKER-6: the exact-match passes of Article.stripPublisherSuffix (chained outlet suffix) --
_SUFFIX_SEPS = (" - ", " — ", " – ", " | ", " · ", " :: ")
_SQUISH = re.compile(r"[\s\-_.]+")

def _strip_suffix_once(raw_title: str, source: str, allow_short_tail: bool) -> str:
    """Article.stripPublisherSuffixOnce, r1116 shared title rule (NEWS-03 / CN-07): a trailing
    " - X" or " | X" tail (dash variants included) is cut only when X equals, trimmed and
    case-insensitive, the item's own outlet name. A generic short tail is never cut: the old
    short-tail pass dropped real headline segments ("Song Review: ATEEZ - Up", "Buried Treasure:
    NCT Dream - Pressure"). [allow_short_tail] is kept for the call sites and no longer cuts."""
    title = raw_title.strip()
    if not title:
        return title
    pub = source.strip().lower()
    if not pub:
        return title
    for sep in _SUFFIX_SEPS:
        idx = title.rfind(sep)
        if idx <= 8:
            continue
        if title[idx + len(sep):].strip().lower() == pub:
            return title[:idx].strip()
    return title

# r1007 NS6 (car, Bollywood Today Latest): "<headline> | Bollywood - Hindustan Times" kept its
# " | Bollywood" desk label after the outlet suffix was cut, so it was shown and voiced, and the copy
# did not fold onto the direct feed's bare headline. The apps' MergedTitleDedup.kt
# SECTION_TAIL_LABELS / isSectionLabel / stripSectionTail, same words (parity, pinned by a test).
_SECTION_LABELS = frozenset((
    "bollywood", "hollywood", "tollywood", "kollywood", "mollywood", "sandalwood", "entertainment",
    "music", "movies", "movie", "film", "films", "cinema", "tv", "television", "ott", "web series",
    "celebrity", "celebrities", "celebs", "lifestyle", "showbiz", "culture", "arts", "trending",
    "viral", "news", "latest", "breaking", "tech", "technology", "gadgets", "mobile", "science",
    "gaming", "games", "business", "markets", "market", "economy", "finance", "money", "stocks",
    "crypto", "investing", "personal finance", "anime", "manga", "k-pop", "kpop", "k-drama",
    "kdrama", "k-dramas", "korean drama", "watch", "video", "videos", "photos", "photo", "fotos",
    "foto", "gallery", "photo gallery", "in pics", "pics", "entretenimiento", "entretenimento",
    "espectáculos", "espetáculos", "música", "cine", "televisión", "televisão", "famosos",
    "cultura", "luces", "tecnología", "tecnologia", "economía", "economia", "mercados", "negocios",
    "negócios", "finanzas", "finanças", "premercado", "bolsa", "noticias", "notícias",
    "spettacoli", "spettacolo", "musica", "finanza", "mercati", "borsa", "unterhaltung", "musik",
    "kino", "wirtschaft", "finanzen", "börse", "technik", "divertissement", "musique", "cinéma",
    "économie", "bourse", "marchés", "hiburan", "seleb", "selebriti", "gaya hidup", "teknologi",
    "ekonomi", "bisnis", "berita", "giải trí", "âm nhạc", "điện ảnh", "văn hóa", "văn hoá",
    "kinh doanh", "công nghệ", "thế giới sao", "sao việt",
))

def is_section_label(tail: str) -> bool:
    """MergedTitleDedup.isSectionLabel: only a desk or media label, optionally followed by "News"."""
    t = unicodedata.normalize("NFC", tail.strip()).lower()
    if not t or len(t) > 30:
        return False
    if t in _SECTION_LABELS:
        return True
    return t.endswith(" news") and t[:-5].rstrip() in _SECTION_LABELS

def strip_section_tail(title: str) -> str:
    """MergedTitleDedup.stripSectionTail: a trailing " | <Section>" label is cut (head >= 8 chars)."""
    t = title.strip()
    i = t.rfind(" | ")
    if i < 8:
        return t
    return t[:i].rstrip() if is_section_label(t[i + 3:]) else t

def _display_source(source: str) -> str:
    """Article.displaySource for a manifest item (no realPublisher)."""
    return source.replace(" (English)", "").replace(" (Spanish)", "").replace(" (Portuguese)", "")

def device_clean_title(title: str, source: str) -> str:
    """Article.cleanTitle as the appning app computes it for a manifest item (the shown title): up to
    3 exact outlet-name passes (r1116 shared title rule; the name with and without its roster edition
    tag, e.g. "Kenh14 Musik (VN)" and "Kenh14 Musik"), then a desk label left behind."""
    src = _display_source(source)
    names = [n for n in dict.fromkeys((src, spoken_source(src))) if n.strip()]
    t = title
    for _ in range(3):
        n = t
        for name in names:
            n = _strip_suffix_once(n, name, False)
        if n == t:
            break
        t = n
    return strip_section_tail(t)

def strip_outlet_suffix(title: str, source: str) -> str:
    """r1007 NS-19 on the voiced title: " | Outlet - Outlet" and every other trailing suffix that
    names the item's own outlet are cut (exact passes only, up to 3), so the car does not read the
    outlet two or three times. Kept unchanged when the cut would change the title the app SHOWS for
    this row (its short-tail pass would then eat a real headline segment) or leave too little."""
    src = _display_source(source)
    names = [n for n in dict.fromkeys((src, spoken_source(src))) if n.strip()]
    t = title
    for _ in range(3):
        n = t
        for name in names:
            n = _strip_suffix_once(n, name, False)
        n = strip_section_tail(n)   # r1007 NS6: a desk label left after the outlet suffix
        if n == t:
            break
        t = n
    if t == title or len(t) < 12 or device_clean_title(t, source) != device_clean_title(title, source):
        return title
    return t

# -- BAKER-4: FeedQuality.isLowValueStory / isProfaneTitle --
_COMMERCE_CORE = (
    "prime day", "prime deal day", "prime big deal days", "black friday deal", "cyber monday deal",
    "fiesta de ofertas prime", "festa delle offerte prime", "offerte prime", "mega oferta prime",
    "jours flash prime", "promo code", "coupon code", "codice sconto", "código de descuento",
    "cupom de desconto", "deal alert",
)
_COMMERCE_SHOP = (
    "% off", "% de descuento", "% de desconto", "% di sconto", "% rabatt", "prozent rabatt",
    "best deals", "tech deals", "deals on", "price drop", "lowest price", "all-time low",
    "bargain", "bargains", "chollo", "chollos", "en oferta", "em oferta", "in offerta",
    "im angebot", "migliori offerte", "meilleures offres", "bons plans", "bon plan",
    "tiefstpreis", "bestpreis", "mínimo histórico", "precio mínimo", "prezzo minimo",
    "com cupom", "-angebote", "sconto del ", "minimo storico", "in promo ", "festa prime",
)
_COMMERCE_PREFIXES = ("anzeige:", "deal:", "deals:", "baixou:", "heise-angebot:")
_TARGET_VERBS = (" reiterates ", " maintains ", " raises ", " cuts ", " lowers ", " boosts ", " trims ", " lifts ")
# Apps whose manifest rule passes shopMarkers = false (a finance app reads "% off a peak" and
# "coupon" as market vocabulary). Every other app passes true. Pinned by tests/test_feed_quality.py.
SHOP_MARKERS_OFF_APPS = frozenset({"tickerly"})

def _has_year(t: str) -> bool:
    i = t.find("20")
    while i >= 0:
        end = i + 4
        if (end <= len(t) and _fq_digits(t[i:end]) and (i == 0 or not _fq_digits(t[i - 1]))
                and (end == len(t) or not _fq_digits(t[end]))):
            return True
        i = t.find("20", i + 1)
    return False

def _is_template_title(t: str) -> bool:
    if " stock rating" in t:
        return True
    if " price target " in t and any(v in t for v in _TARGET_VERBS):
        return True
    if " declares " in t and " dividend" in t:
        return True
    if "sinopsis sinetron" in t:
        return True
    if "sinopsis " in t and (" episode " in t or " eps " in t or "bioskop trans tv" in t):
        return True
    if " jadwal " in t and ("bioskop trans tv" in t or "acara tv" in t):
        return True
    return False

# r1010 N2-6 (deferred item 1): Indonesian TV programme listing rows ("Saksikan Sinetron Kisah Nyata ...
# Pukul 13.30 WIB di Indosiar", the bare "Kisah Nyata 13.30"). A token walk, no regex. Hype ID only (the
# short-title rung must stay away from finance titles). Parity: hype-id FeedQuality.kt isTvListingTitle,
# the last branch of its isTemplateTitle; pinned by tests/test_tv_listing.py.
_TV_OPENERS = (
    "saksikan ", "tonton ", "nonton ", "jangan lewatkan ", "jangan sampai ketinggalan ",
    "live streaming ", "link streaming ", "link live streaming ",
)
_TV_JADWAL = ("jadwal acara ", "jadwal tv ", "jadwal siaran ", "jadwal tayang ")
_TV_CHANNELS = (
    "indosiar", "sctv", "rcti", "mnctv", "gtv", "antv", "trans tv", "trans7", "trans 7", "net tv",
    "inews", "moji", "vidio", "kompas tv", "tvone", "tv one", "metro tv", "tvri", "rtv", "mentari tv",
)
_TV_SCHED = (
    " sinetron ", " ftv ", " tayang ", " siaran ", " episode ", " eps ", " hari ini ", " malam ini ",
)
_TV_ZONES = frozenset(("wib", "wita", "wit"))
_TV_LISTING_APPS = frozenset({"hype"})
_ASCII_DIGITS = "0123456789"

def _is_clock_token(raw: str) -> bool:
    """"13.30", "8:00" (h < 24, m < 60), ignoring a trailing comma or semicolon."""
    tok = raw.strip(",;")
    if len(tok) not in (4, 5):
        return False
    if tok[-3] not in ".:":
        return False
    h, m = tok[:-3], tok[-2:]
    if not all(c in _ASCII_DIGITS for c in h) or not all(c in _ASCII_DIGITS for c in m):
        return False
    return int(h) < 24 and int(m) < 60

def is_tv_listing_title(title: str) -> bool:
    """True for a TV schedule row: JADWAL; or OPENER and (TIME or CHANNEL); or TIME and CHANNEL and SCHED;
    or a bare "Programme Name 13.30" of 2 to 6 words (SHORT). A news story that only names a time is kept."""
    low = (title or "").lower()
    for ch in (chr(9), chr(10), chr(13), chr(160)):   # tab, LF, CR, no-break space (Kotlin split set)
        low = low.replace(ch, " ")
    words = [w for w in low.split(" ") if w]
    if not words:
        return False
    head = " ".join(words)
    t = f" {head} "
    if any(head.startswith(j) for j in _TV_JADWAL):
        return True
    time_ = False
    for i, w in enumerate(words):
        if not _is_clock_token(w):
            continue
        before = i > 0 and words[i - 1] in ("pukul", "jam")
        after = i + 1 < len(words) and words[i + 1].strip(",;") in _TV_ZONES
        if before or after:
            time_ = True
            break
    channel = any(f" di {c} " in t or f" live {c} " in t for c in _TV_CHANNELS)
    opener = any(head.startswith(o) for o in _TV_OPENERS)
    if opener and (time_ or channel):
        return True
    if time_ and channel and any(x in t for x in _TV_SCHED):
        return True
    w = words[:-1] if words[-1] in _TV_ZONES else words
    if (2 <= len(w) <= 6 and _is_clock_token(w[-1])
            and not any(any(c in _ASCII_DIGITS for c in x) for x in w[:-1])
            and not any(x in ("pukul", "jam") for x in w)):
        return True
    return False

def _after(s: str, delim: str) -> str:
    """Kotlin substringAfter: the whole string when the delimiter is missing."""
    i = s.find(delim)
    return s if i < 0 else s[i + len(delim):]

def _before(s: str, delim: str) -> str:
    i = s.find(delim)
    return s if i < 0 else s[:i]

def _is_sector_list_title(title: str) -> bool:
    """r1007 NS5 (Oct 8 phone check): a sector or industry list page titled with its list name
    and nothing else ("Renewable Energy Stocks", "Consumer Discretionary Stocks - Benzinga").
    Two to four Title-Case words ending in "Stocks". Parity: FeedQuality.kt isSectorListTitle."""
    words = [w for w in _headline_only(title).split(" ") if w]
    if not 2 <= len(words) <= 4:
        return False
    if words[-1].lower() != "stocks":
        return False
    return all(w == "&" or w[0].isupper() or w[0].isdigit() for w in words)

# r1027 W58-15 (anime-brief phone: "Anime Ai Free Premium Account Advanced AI Girlfriend Chat {us45RT}" from a
# hacked non-anime site reached the queue and was read aloud): SEO spam, keyed on the title the user sees. A
# brace-coded tracking token or a give-away phrase. The apps' FeedQuality.kt isSpamTitle is the same rule;
# tests/test_spam_title.py and the apps' R1027DataLayerTest pin the same vectors.
_SPAM_CODE_TOKEN = re.compile(r"\{[A-Za-z0-9]{4,10}\}")
SPAM_TITLE_MARKERS = (
    "free premium account", "premium account free", "unlimited coins", "unlimited gems", "free robux",
    "free v-bucks", "free vbucks", "no human verification", "mod apk download", "apk download free",
)

def is_spam_title(title: str) -> bool:
    t = title or ""
    if _SPAM_CODE_TOKEN.search(t):
        return True
    low = t.lower()
    return any(m in low for m in SPAM_TITLE_MARKERS)

# r1027 W58-15 / W54-1: an institution that is not a news outlet ("NYC Health + Hospitals", a hacked
# hospital site Google News listed as the publisher) never supplies a story. Keyed on the publisher name
# the user sees (realPublisher, else source). The apps' FeedQuality.kt isOffTopicOutlet is the same list.
OFF_TOPIC_OUTLET_MARKERS = (
    " hospital ", " hospitals ", "medical center", "medical centre", "health system", "school district",
    " county of ", " city of ", " department of ", " ministry of ", ".gov ",
)

def is_off_topic_outlet(publisher) -> bool:
    if not publisher or not str(publisher).strip():
        return False
    p = " " + re.sub(r"\s+", " ", str(publisher).lower().replace("+", " ")).strip() + " "
    return any(m in p for m in OFF_TOPIC_OUTLET_MARKERS)

def is_low_value_story(title: str, article_url: str, shop_markers: bool = True,
                       tv_listing: bool = False, publisher=None) -> bool:
    """A deals post, an evergreen price-prediction page, a Benzinga /money/ guide, a dubbed
    back-catalog episode drop, a wire template (broker note, dividend declaration, TV listing),
    or (r1027) SEO spam (is_spam_title)."""
    t = " " + (title or "").lower().strip() + " "
    head = t.strip()
    if is_spam_title(title or ""):
        return True
    if is_off_topic_outlet(publisher):
        return True
    if any(head.startswith(p) for p in _COMMERCE_PREFIXES):
        return True
    if any(m in t for m in _COMMERCE_CORE):
        return True
    if shop_markers and any(m in t for m in _COMMERCE_SHOP):
        return True
    if "price prediction" in t and _has_year(t):
        return True
    if "dub) - episode " in t or "dub) – episode " in t:
        return True
    if _is_template_title(t):
        return True
    if tv_listing and is_tv_listing_title(t):   # r1010 N2-6, Hype ID only
        return True
    if _is_sector_list_title(title or ""):
        return True
    u = (article_url or "").lower()
    rest = _after(u, "://")
    host = _before(rest, "/")
    host = host[4:] if host.startswith("www.") else host
    return host == "benzinga.com" and _after(rest, "/").startswith("money/")

_PROFANE_WORDS = frozenset((
    "fuck", "fucks", "fucking", "fucked", "motherfucker", "shit", "shits", "bullshit",
    "bitch", "bitches", "asshole", "assholes", "cunt", "slut", "whore",
    "mierda", "joder", "puta", "caralho", "porra", "merda",
    "bangsat", "kontol", "memek",
))

def _has_censored_word(s: str) -> bool:
    i = s.find("*")
    while i > 0:
        j = i
        while j < len(s) and s[j] == "*":
            j += 1
        if s[i - 1].isalpha() and j < len(s) and s[j].isalpha():
            return True
        i = s.find("*", j)
    return False

def is_profane_title(title: str) -> bool:
    """A headline with a censored word ("D*ck!") or a short profanity list, token-matched."""
    t = title or ""
    return _has_censored_word(t) or any(w in _PROFANE_WORDS for w in fq_tokens(t))

def shop_markers_for(manifest: str) -> bool:
    return manifest.split("_")[0] not in SHOP_MARKERS_OFF_APPS

def tv_listing_for(manifest: str) -> bool:
    return manifest.split("_")[0] in _TV_LISTING_APPS

# r1116 CN-15: the finance and tech car lists voiced disaster and politics stories the phone hides
# ("Kebakaran ... 11 Orang Tewas", "Nach Terroranschlag: Jordanien laesst Telegram sperren"). The phone's
# own term lists (tickerly NewsApi.kt OFF_TOPIC_TERMS; circuitly NewsApi.kt OFF_TOPIC_TERMS and
# GN_HARD_NEWS_TERMS), copied verbatim into topic_gates.json, plus the id / vi casualty words the
# report named; token-matched on title + summary like containsToken.
def _load_topic_gates() -> dict:
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "topic_gates.json"), encoding="utf-8") as f:
            raw = json.load(f)
        return {app: tuple(t.lower() for terms in lists.values() for t in terms)
                for app, lists in raw.items() if not app.startswith("_")}
    except Exception as e:
        print(f"[topic gate] unavailable: {e}")
        return {}
TOPIC_GATES = _load_topic_gates()

def _token_char(c: str) -> bool:
    return c.isalnum() or unicodedata.category(c) in ("Mn", "Mc", "Me") or c in "‌‍"

def contains_token(hay: str, needle: str) -> bool:
    """The apps' containsToken: needle at word boundaries (letters, digits, marks and joiners continue a word)."""
    if not needle:
        return False
    i = hay.find(needle)
    while i >= 0:
        end = i + len(needle)
        if (i == 0 or not _token_char(hay[i - 1])) and (end >= len(hay) or not _token_char(hay[end])):
            return True
        i = hay.find(needle, i + 1)
    return False

def is_off_topic_for(manifest: str, title: str, summary: str) -> bool:
    terms = TOPIC_GATES.get(manifest.split("_")[0])
    if not terms:
        return False
    hay = unicodedata.normalize("NFC", f"{title} {summary}").lower()
    return any(contains_token(hay, t) for t in terms)

# r1116 FM-05 (LEGAL r1116): outlets whose published terms bar commercial or aggregated reuse, or whose
# feeds carry full text. The workers no longer fetch them (rosters disabled, reversible); this list stops
# the carry-forward from keeping their already-baked rows for up to 72 h. Matched on the manifest
# "source" name, case-insensitive, dash variants folded, a trailing "(..)" edition tag ignored.
TERMS_DISABLED_SOURCES = frozenset((
    "20minutos música", "abc españa cultura", "abc españa espectáculos", "billboard k-pop",
    "clarín espectáculos", "antara hiburan", "antara news hiburan", "cnn indonesia hiburan",
    "india tv - entertainment", "times of india - entertainment", "bollywood hungama", "koimoi",
    "bollywood bubble", "bbc news - business", "bbc news - economy", "ansa - economia",
    "ansa - economia/pmi", "cnbc indonesia - entrepreneur", "cnbc indonesia - market",
    "cnbc indonesia - my money", "cnbc indonesia - news", "cnbc indonesia - syariah", "india tv - paisa",
))

def _source_key(name: str) -> str:
    n = unicodedata.normalize("NFC", (name or "").strip()).lower().replace("\u2014", "-").replace("\u2013", "-")
    if n.endswith(")") and " (" in n:
        n = n[:n.rfind(" (")]
    return " ".join(n.split())

def is_terms_disabled_source(article: dict) -> bool:
    return _source_key(article.get("source") or "") in TERMS_DISABLED_SOURCES

def drops_row(article: dict, manifest: str) -> bool:
    """True for a row the appning app drops from this manifest by a stateless rule (BAKER-4)."""
    title, url = article.get("title") or "", article.get("articleUrl") or ""
    publisher = article.get("realPublisher") or article.get("source")
    return (is_low_value_story(title, url, shop_markers_for(manifest), tv_listing_for(manifest), publisher)
            or is_profane_title(title)
            or is_off_topic_for(manifest, title, article.get("summary") or "")
            or is_terms_disabled_source(article))

# -- BAKER-4: FeedQuality.dedupeNearDuplicates (one story from several outlets, a re-titled copy) --
_NEAR_DUP_STOP = frozenset((
    "the", "and", "for", "with", "this", "that", "from", "his", "her", "its", "after", "has",
    "have", "who", "how", "why", "what", "will", "new", "says", "say", "are", "was", "were",
    "into", "about", "over", "than", "their", "they", "you", "your", "our", "not", "but", "all", "can",
    "los", "las", "una", "del", "por", "para", "con", "que", "sus", "como", "sobre", "dos",
    "nao", "mais", "seu", "sua", "yang", "dan", "ini", "itu", "untuk", "dari", "dengan", "pada",
))
NEAR_DUP_WINDOW_MS = 36 * 3600 * 1000

def _headline_only(title: str) -> str:
    t = title.strip()
    i = t.rfind(" - ")
    return t[:i] if i > 0 else t

def near_dup_tokens(title: str) -> frozenset:
    return frozenset(w for w in fq_tokens(_headline_only(title or ""))
                     if (_fq_digits(w) or len(w) >= 3) and w not in _NEAR_DUP_STOP)

def is_near_duplicate_title(a: frozenset, b: frozenset) -> bool:
    if not a or not b:
        return False
    na = {w for w in a if _fq_digits(w)}
    nb = {w for w in b if _fq_digits(w)}
    if na and nb and na != nb:
        return False
    shared = len(a & b)
    small = min(len(a), len(b))
    if a == b:
        return small >= 4
    if small >= 4 and shared == small:
        return True
    if small >= 5 and shared * 5 >= small * 4:
        return True
    union = len(a) + len(b) - shared
    return shared >= 4 and shared * 5 >= union * 3

_AGGREGATOR_FEED_HOSTS = frozenset({"news.google.com"})

def _url_host(url: str | None) -> str | None:
    """OutletName.urlHostOf."""
    if not url or not url.strip():
        return None
    s = url.strip()
    k = s.find("://")
    if k >= 0:
        s = s[k + 3:]
    ends = [i for i in (s.find("/"), s.find("?"), s.find("#")) if i >= 0]
    if ends:
        s = s[:min(ends)]
    s = _before(s.rsplit("@", 1)[-1], ":").lower()
    s = s[4:] if s.startswith("www.") else s
    return s if "." in s and " " not in s else None

def _is_date_run(run: str) -> bool:
    if len(run) not in (6, 8):
        return False
    y, m = int(run[:4]), int(run[4:6])
    if not 1990 <= y <= 2099 or not 1 <= m <= 12:
        return False
    return len(run) == 6 or 1 <= int(run[6:8]) <= 31

def article_number_key(url: str) -> str | None:
    """The site plus the 6+ digit runs of a link's path (never a date, never an aggregator link)."""
    host = _url_host(url)
    if host is None:
        return None
    host = host[2:] if host.startswith("m.") else host
    if host in _AGGREGATOR_FEED_HOSTS:
        return None
    after = _after(url, "://")
    slash = after.find("/")
    if slash < 0:
        return None
    path = _before(_before(after[slash:], "?"), "#")
    runs = [r for r in re.findall(r"[0-9]+", path) if len(r) >= 6 and not _is_date_run(r)]
    return host + "|" + "|".join(runs) if runs else None

def is_retitled_copy(key_a: str | None, key_b: str | None, a: frozenset, b: frozenset) -> bool:
    return key_a is not None and key_a == key_b and len(a & b) >= 3

def _is_aggregator_copy(a: dict) -> bool:
    """MergedTitleDedup.isAggregatorCopy (Kotlin substringAfter("://", "") is "" without a scheme)."""
    u = a.get("articleUrl") or ""
    rest = u[u.find("://") + 3:] if "://" in u else ""
    host = _before(_before(rest, "/"), "?").lower()
    return host == "news.google.com" or host.endswith(".news.google.com") or a.get("realPublisher") is not None

def dedupe_near_duplicates(items: list, prefer=None) -> list:
    """FeedQuality.dedupeNearDuplicates: the later copies of one story (same meaningful headline
    words, or one article number re-titled) published within 36 h go; the copy kept is an outlet's
    own before an aggregator copy, then one with a picture, then list order. [prefer] (baker only)
    ranks its items first: plan_manifest passes "MP3 already in R2", so a listed story never gives
    way to an unbaked copy. With prefer=None this is the apps' function."""
    if len(items) < 2:
        return items
    toks = [near_dup_tokens(a.get("title") or "") for a in items]
    nums = [article_number_key(a.get("articleUrl") or "") for a in items]
    pub = [_pub_ms(a) for a in items]

    def rank(i: int) -> tuple:
        a = items[i]
        r = (2 if _is_aggregator_copy(a) else 0) + (0 if (a.get("imageUrl") or "").strip() else 1)
        return ((0 if prefer is None or prefer(a) else 1), r)

    keep = [False] * len(items)
    kept: list = []
    for i in sorted(range(len(items)), key=lambda i: (rank(i), i)):
        if not any(abs(pub[k] - pub[i]) <= NEAR_DUP_WINDOW_MS
                   and (is_near_duplicate_title(toks[i], toks[k]) or is_retitled_copy(nums[i], nums[k], toks[i], toks[k]))
                   for k in kept):
            keep[i] = True
            kept.append(i)
    return [a for i, a in enumerate(items) if keep[i]]

# r1010 N2-2: a publisher's read-more marker ends the teaser; what follows is a promo call to action
# ("[Lire la suite] Si vous voulez recevoir les meilleures actus Frandroid sur WhatsApp ..."), shown and
# voiced inside the 350-char snippet. Cut the summary at the earliest marker that starts at index 60 or later
# (some teaser text before it). Literal list, case-insensitive, no regex. "[...]" and the one-character
# ellipsis in brackets mark a mid-text cut, not a footer, and are not markers. Parity: the apps'
# SocialResidue.kt READ_MORE_MARKERS / cutReadMorePromo (RSS stripLinkJunk and the manifest summary map).
READ_MORE_MARKERS = (
    "[Lire la suite]", "[Read more]", "[Leer mas]", "[Leer más]", "[Leia mais]",
    "[Weiterlesen]", "[Continua a leggere]", "[Doc them]", "[Đọc thêm]",
)
# r1116 CN-06: unbracketed feed tails that were read aloud on the car. Soompi "... Continue reading
# <the headline again>", t3n "...neue Rolleweiterlesen auf t3n.de" (glued to the last word, so the
# literal find matches inside it), Viva "Simak selengkapnya". Same index floor as the others. Kept
# apart from READ_MORE_MARKERS (pinned to the apps' SocialResidue.kt list) until the apps carry them.
READ_MORE_MARKERS_CAR = ("Continue reading", "weiterlesen auf t3n.de", "Simak selengkapnya")
READ_MORE_MIN_INDEX = 60

def cut_read_more_promo(summary: str) -> str:
    if not summary:
        return summary
    low = summary.lower()
    cut = -1
    for m in READ_MORE_MARKERS + READ_MORE_MARKERS_CAR:
        i = low.find(m.lower())
        if i >= READ_MORE_MIN_INDEX and (cut < 0 or i < cut):
            cut = i
    return summary if cut < 0 else summary[:cut].rstrip()

def r1007_text(article: dict) -> dict:
    """The r1007 text rules on one article, in the apps' RssParser order: entities decoded; the
    summary's code run (strip_code_residue) and syndication footer removed; a cut TOI title repaired
    and the item's own outlet suffix cut from the title. The same dict when nothing changes."""
    title, summary, src = article.get("title"), article.get("summary"), article.get("source") or ""
    nt, ns = title, summary
    if isinstance(title, str) and title:
        nt = decode_entities(title)
        rep = repair_cut_headline(nt.strip(), decode_entities(src).strip())
        if rep != nt.strip():
            nt = rep
        nt = strip_outlet_suffix(nt, src)
    if isinstance(summary, str) and summary:
        ns = cut_read_more_promo(strip_posted_first_footer(strip_code_residue(decode_entities(summary))))
    if nt == title and ns == summary:
        return article
    return {**article, "title": nt, "summary": ns}

def sanitize_article(article: dict) -> dict:
    # Sep 26 2026 (JS): the summary is stored and voiced without a code run (see strip_code_residue).
    # Oct 8 2026 (r1007 BK): and with the r1007 text rules (r1007_text), stored as voiced.
    return without_code_residue(r1007_text({k: (fix_surrogates(v) if isinstance(v, str) else v)
                                            for k, v in article.items()}))

# Sep 24 2026 (r6): a roster edition tag ("KoreanIndo (ID)", "Kenh14 Star (VN)",
# "Investing.com France (FR)") must not be READ ALOUD. Spoken text only: the manifest
# "source" field is untouched, because on kpop-tropic it is the appning logo key.
# Same rule as the workers' stripEditionTag: a 2-letter upper-case code, alone or as
# the head of "(AA/Region)". Anything else ("Quem (Globo, BR)") stays.
def spoken_source(name: str) -> str:
    n = name.rstrip()
    if not n.endswith(")"):
        return name
    op = n.rfind(" (")
    if op <= 0:
        return name
    tag = n[op + 2:-1]
    head = tag.split("/")[0]
    is_code = len(head) == 2 and head.isascii() and head.isalpha() and head.isupper()
    if not is_code or (len(tag) != 2 and len(tag) < 4):
        return name
    return n[:op].rstrip()

# r1116 CN-05: the spoken summary is cut like the phone's Article.snippet = TextCut.kt cutToBudget
# (kpop-today-app data/model/TextCut.kt), not sliced at 350: 22% of the car summaries stopped inside a
# word. The last real sentence end at or after minKeep (a full stop first, an ellipsis only when no full
# stop fits), else the last whole word plus an ellipsis. A text within the budget is returned unchanged.
_TC_OPENERS = '"\u201c\u2018([\u00ab'
_TC_CLOSERS = '"\')]\u201d\u2019\u00bb'
_TC_TAIL_TRIM = ',;:-\u2013\u2014("\u201c'
_TC_ABBR = frozenset((
    "dr", "mr", "mrs", "ms", "prof", "jr", "sr", "st", "vs", "etc", "approx", "dept",
    "inc", "corp", "ltd", "co", "bros", "govt", "pvt", "smt", "rs", "ft", "feat", "mt", "intl",
    "sra", "srta", "dra", "profa", "sta", "sto", "lic", "ing", "avda", "gral", "pdte",
    "aprox", "pág", "págs", "cía", "cia", "ltda", "ej", "exmo", "excmo",
    "bzw", "usw", "vgl", "evtl", "ggf", "inkl", "zzgl", "ca", "mio", "mrd",
    "mme", "mlle", "ste", "cf", "env", "dott", "avv", "sig", "ecc",
    "tn", "ny", "nn", "bpk", "sdr", "sdri", "jl", "jln", "dll", "dsb", "dst", "hj", "drs", "rp",
))
_TC_ABBR_CASED = frozenset((
    "Jan", "Feb", "Mar", "Apr", "Jun", "Jul", "Aug", "Sep", "Sept", "Oct", "Nov", "Dec",
    "Gen", "Col", "Capt", "Lt", "Sgt", "Gov", "Sen", "Rep", "Rev", "Hon", "Pres", "Ave", "Av",
    "Me", "MM", "Ud", "Uds", "Ir",
    "TP", "PGS", "GS", "TS", "ThS", "BS", "KS", "TT",
    "\u0921\u0949", "\u092a\u094d\u0930\u094b",
))
_TC_NUM_ABBR = frozenset(("no", "nos", "nr", "num", "núm", "art", "vol", "p", "pp", "hal", "tel"))

def _tc_digit(c: str) -> bool:
    return unicodedata.category(c) == "Nd"

def _tc_word(c: str) -> bool:
    return c.isalpha() or c == "." or unicodedata.category(c) in ("Mn", "Mc")

def _tc_abbrev_dot(text: str, p: int) -> bool:
    if p > 0 and text[p - 1] in ".\u2026":
        return False
    s = p
    while s > 0 and _tc_word(text[s - 1]):
        s -= 1
    if s == p:
        return False
    token = text[s:p]
    if "." in token:
        return True
    if len(token) == 1 and token.isupper():
        if s > 0 and _tc_digit(text[s - 1]):
            return False
        b = s - 1
        while b >= 0 and text[b] == " ":
            b -= 1
        return not (b >= 0 and _tc_digit(text[b]))
    if token in _TC_ABBR_CASED or token.lower() in _TC_ABBR:
        return True
    if token.lower() in _TC_NUM_ABBR:
        n = p + 1
        while n < len(text) and text[n].isspace():
            n += 1
        return n < len(text) and (_tc_digit(text[n]) or text[n] == "#")
    return False

def _tc_run_on(text: str, p: int, e: int) -> bool:
    if e != p + 1:
        return False
    n = e
    while n < len(text) and text[n] in _TC_OPENERS:
        n += 1
    if n + 1 >= len(text) or not text[n].isalpha():
        return False
    q = p
    while q > 0 and text[q - 1] in _TC_CLOSERS:
        q -= 1
    s = q
    while s > 0 and text[s - 1] != "." and _tc_word(text[s - 1]):
        s -= 1
    if q - s < 2:
        d = q
        while d > 0 and _tc_digit(text[d - 1]):
            d -= 1
        if q - d < 2 or (d > 0 and (text[d - 1] in ".," or text[d - 1].isalpha())):
            return False
        return text[n].isupper() and text[n + 1].islower()
    if s > 0 and (text[s - 1] in "./@" or _tc_digit(text[s - 1])):
        return False
    prev, nxt = text[q - 1], text[n]
    if nxt.isupper():
        return text[n + 1].islower() or prev.islower()
    return not nxt.islower() and not prev.islower() and not prev.isupper()

def _tc_sentence_end(text: str, p: int, mx: int, ellipsis_ok: bool) -> int:
    c = text[p]
    if c not in ".!?\u0964\u2026":
        return -1
    ellipsis = c == "\u2026" or (c == "." and p > 0 and text[p - 1] == ".")
    if ellipsis and not ellipsis_ok:
        return -1
    e = p + 1
    while e < len(text) and text[e] in _TC_CLOSERS:
        e += 1
    if e > mx:
        return -1
    if e < len(text) and not text[e].isspace() and text[e] != "\u2026" and not _tc_run_on(text, p, e):
        return -1
    if c == "." and _tc_abbrev_dot(text, p):
        return -1
    return e

def cut_to_budget(text: str, mx: int, min_keep: int) -> str:
    """TextCut.kt cutToBudget (r1007 NS7), ported for the spoken summary (r1116 CN-05)."""
    if len(text) <= mx:
        return text
    if mx < 2:
        return text[:mx]
    floor = max(1, min(min_keep, mx))
    for ellipsis_ok in (False, True):
        p = mx - 1
        while p >= floor:
            end = _tc_sentence_end(text, p, mx, ellipsis_ok)
            if end > 0:
                return text[:end]
            p -= 1
    s = mx - 1
    while s > 0 and not text[s].isspace():
        s -= 1
    head = text[:s] if s >= floor else text[:mx - 1]
    return head.rstrip(" \t\n\r\f\v" + _TC_TAIL_TRIM).rstrip() + "\u2026"

def text_for(article: dict, app: str = "") -> str:
    # r1010 N2-7: a single hashtag in the title is read as words, as the summary rule already does.
    # r1019 N2-18: [app] (the phonetics key) keeps a dictionary name's case, as the apps do.
    # r1027: and a social handle in the title is never voiced (strip_title_handles, the apps' stripTitleHandles).
    title = strip_title_handles(split_single_hashtags(clean_text(article.get("title", "")), app))
    # Sep 26 2026 (SX): a social handle, photo credit or embed line in the summary is never voiced.
    # The appning apps plan the headline cut on the same cleaned summary (BakedHeadlineCut).
    # Sep 26 2026 (JS): nor a code run (a <script> body the worker left in the summary). The title is
    # only gets the single-hashtag step (split_single_hashtags). Manifest summaries are already stored without it (idempotent).
    summary = strip_social_residue(clean_text(strip_code_residue(article.get("summary", "") or "")))
    source = spoken_source(clean_text(article.get("source", "")))
    body_parts = []
    if source:
        body_parts.append(f"{source},")
    if title:
        body_parts.append(title)
        if not title.endswith((".", "!", "?")):
            body_parts.append(".")
    if summary and summary.lower() != title.lower():
        body_parts.append(cut_to_budget(summary, FAIR_USE_SNIPPET, FAIR_USE_SNIPPET // 3))  # fair-use excerpt cap (r1116 CN-05)
    body = " ".join(body_parts).strip()
    return body[:MAX_TEXT_LEN]

def synth_to_mp3(text: str, lang: str, tld: str) -> bytes:
    tts = gTTS(text=text, lang=lang, tld=tld, slow=False)
    buf = BytesIO()
    tts.write_to_fp(buf)
    return buf.getvalue()

# ---------- Per-app bake loop ----------------------------------------------

def bake_app(app: dict[str, Any], breaker: "ThrottleBreaker | None" = None) -> tuple[int, int]:
    """Returns (baked_count, skipped_count) for logging. With a breaker (main()), its
    gTTS calls share the pass's 429 breaker and stop when it opens."""
    slug = app["slug"]
    lang = app["lang"]
    tld = app["tld"]
    feed_url = app["feed_url"]
    baked = 0
    skipped = 0
    seen_ids: set[str] = set()
    force = FORCE_APP in (slug, "all")
    if force:
        print(f"[{slug}] FORCE re-bake: ignoring R2 cache + per-app cap")

    for category in app["categories"]:
        try:
            r = requests.get(f"{feed_url}?category={category}", timeout=FEED_TIMEOUT_S)
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            print(f"[{slug}/{category}] feed fetch failed: {e}")
            continue

        items = [sanitize_article(a) for a in data.get("items", []) if isinstance(a, dict)]
        print(f"[{slug}/{category}] feed has {len(items)} items")

        for article in items:
            aid = article.get("id")
            if not aid or aid in seen_ids:
                continue
            seen_ids.add(aid)

            key = article_key(aid)
            try:
                if not force and r2_exists(key):
                    skipped += 1
                    continue
            except Exception as e:
                print(f"[{slug}] head_object failed for {aid[:30]}: {e}")
                continue

            text = text_for(article, app.get("phonetics", slug))
            # Sep 26 2026: the table key, not the slug ("hype" has no table; "hype_id" does).
            text = apply_phonetics(text, app.get("phonetics", slug))
            if len(text) < MIN_TEXT_LEN:
                print(f"[{slug}] skipping {aid[:30]}: text too short ({len(text)} chars)")
                continue

            try:
                mp3 = breaker.synth(text, lang, tld, who=slug) if breaker else synth_to_mp3(text, lang, tld)
                upload(key, mp3)
                baked += 1
                print(f"[{slug}] baked {aid[:40]}... -> {key} ({len(mp3)} bytes)")
            except Exception as e:
                print(f"[{slug}] bake failed for {aid[:30]}: {e}")
                if breaker and breaker.tripped:
                    return baked, skipped
                if not is_throttle(e):
                    traceback.print_exc()
                continue

            if not force and baked >= MAX_NEW_BAKES_PER_APP:
                print(f"[{slug}] hit per-app bake cap ({MAX_NEW_BAKES_PER_APP}); stopping")
                return baked, skipped

    return baked, skipped

# ---------- Hindi pass -----------------------------------------------------

def bake_hindi(app: dict[str, Any]) -> tuple[int, int]:
    """Bake the Hindi feed with gTTS hi. Incremental on the cron (skips already-
    baked keys, like English); FORCE_APP=bollywood_hi/all_hi re-bakes all."""
    slug = app["slug"]
    force = FORCE_APP in (slug, "all", "bollywood_hi", "all_hi")
    baked = 0
    skipped = 0
    try:
        r = requests.get(app["feed_url"], timeout=FEED_TIMEOUT_S)
        r.raise_for_status()
        items = [sanitize_article(a) for a in r.json().get("items", []) if isinstance(a, dict)]
    except Exception as e:
        print(f"[{slug}/hi] feed fetch failed: {e}")
        return 0, 0
    print(f"[{slug}/hi] feed has {len(items)} items (force={force})")
    for article in items:
        aid = article.get("id")
        if not aid:
            continue
        key = article_key(aid)
        if not force and r2_exists(key):
            skipped += 1
            continue
        # Amar Ujala gives clean Hindi title + summary, so read the full text like
        # the English path; phonetics_hi transliterates any Latin names to Devanagari.
        text = apply_phonetics(text_for(article, app["phonetics_slug"]), app["phonetics_slug"])
        if len(text) < MIN_TEXT_LEN:
            continue
        try:
            mp3 = synth_to_mp3(text, app["lang"], app["tld"])
            upload(key, mp3)
            baked += 1
            print(f"[{slug}/hi] baked {aid[:40]} -> {key} ({len(mp3)} bytes)")
        except Exception as e:
            print(f"[{slug}/hi] bake failed for {aid[:30]}: {e}")
            traceback.print_exc()
        if not force and baked >= MAX_NEW_HINDI_BAKES:
            break
    print(f"[{slug}/hi] done: baked={baked} skipped={skipped} (force={force})")
    return baked, skipped

# ---------- Manifest pass (appning source of truth) ------------------------

def write_manifest(name: str, items: list[dict]) -> None:
    """Write the baked-article manifest to R2 as ArticleFeed-shaped JSON. The
    appning app reads this single global object, so every device sees the same
    list and every id in it is guaranteed to have an MP3 in the same bucket."""
    # fix_surrogates is a last-resort guard here (ingest sanitizing should make it
    # a no-op): a stray surrogate must never kill the run at the final write again.
    # Sep 26 2026 (JS): carried items and the Soundica FM merges were written by an older
    # pass, so the code-residue rule runs here too (a no-op on clean items).
    items = [without_code_residue(a) if isinstance(a, dict) else a for a in items]
    body = fix_surrogates(json.dumps(
        {"generatedAtMs": int(time.time() * 1000), "items": items},
        ensure_ascii=False,
    )).encode("utf-8")
    s3.put_object(
        Bucket=R2_BUCKET,
        Key=f"{name}.json",
        Body=body,
        ContentType="application/json; charset=utf-8",
        CacheControl="public, max-age=120",
    )
    print(f"[{name}] wrote manifest {name}.json ({len(items)} items, {len(body)} bytes)")

# Sep 26 2026 (GC4 handoff): a gTTS throttle and a stalled run look the same from outside:
# every synth fails, carry-forward keeps the manifest full, and the car hears day-old news.
# A manifest that had fresh stories to bake and baked none of them (they failed, or the
# 429 breaker deferred them) is recorded here; main() prints it and exits non-zero so the
# pass shows as FAILED. The workflow loop survives a failed pass.
_STARVED: list = []
MIN_MANIFEST_ITEMS = 5

# ---------- gTTS throttle circuit breaker ----------------------------------
# Sep 26 2026 (BK). Run 36174562701 (Sep 25, 10 passes over 5 h): gTTS answered
# "429 (Too Many Requests)" to the runner IP after ~476 synths in pass 1 and never let up.
# Passes 2-10 baked 0 stories and still sent 540-694 synth requests each (every excluded
# story retried on every pass, in every manifest, plus the re-voice): 5,908 failures in one
# run. Now a 429 gets ONE retry after a short jittered sleep, and THROTTLE_TRIP_429S 429s in
# a row open the breaker: no synth (fresh or re-voice) is attempted for the rest of the pass,
# the manifests are written with what is confirmed in R2, and the next pass tries again.
# The voice, language, tld and engine are unchanged.
THROTTLE_TRIP_429S = 3
THROTTLE_RETRY_BASE_S = 4.0
THROTTLE_RETRY_JITTER_S = 4.0
_sleep = time.sleep   # tests replace this
_THROTTLE_CODE = re.compile(r"\b429\b")

def is_throttle(e: BaseException) -> bool:
    """A gTTS 429: the HTTP status when gTTS kept the response, else its message."""
    if getattr(getattr(e, "rsp", None), "status_code", None) == 429:
        return True
    s = str(e)
    return bool(_THROTTLE_CODE.search(s)) and "too many requests" in s.lower()

class BreakerOpen(Exception):
    """Raised instead of a synth request once the breaker is open for this pass."""

class ThrottleBreaker:
    """Every gTTS call of a pass goes through one instance of this."""

    def __init__(self, trip_after: int = THROTTLE_TRIP_429S):
        self.trip_after = trip_after
        self.consecutive = 0   # 429s since the last successful synth
        self.total_429 = 0     # 429s this pass
        self.attempts = 0      # synth calls made this pass (a retry is a call)
        self.tripped = False

    def synth(self, text: str, lang: str, tld: str, who: str = "", retry: bool = True) -> bytes:
        tries = 2 if retry else 1
        for n in range(tries):
            if self.tripped:
                raise BreakerOpen("gTTS breaker open for this pass")
            self.attempts += 1
            try:
                mp3 = synth_to_mp3(text, lang, tld)
            except Exception as e:
                if not is_throttle(e):
                    raise
                self.total_429 += 1
                self.consecutive += 1
                if self.consecutive >= self.trip_after:
                    self.tripped = True
                    print(f"[throttle] {self.consecutive} gTTS 429s in a row (last at {who}): breaker OPEN, "
                          "no more synth this pass; manifests keep what is confirmed, the next pass retries")
                    raise
                if n + 1 < tries:
                    _sleep(THROTTLE_RETRY_BASE_S + random.uniform(0, THROTTLE_RETRY_JITTER_S))
                    continue
                raise
            self.consecutive = 0
            return mp3
        raise BreakerOpen("unreachable")

# ---------- Pass order: plan, fresh round-robin, write, re-voice -----------
# Sep 26 2026 (BK): a pass is now plan -> fresh round-robin -> write -> re-voice, across ALL
# manifests, instead of bake-then-write one manifest at a time. Before, the first manifests
# in the rotation drained the gTTS budget (Sep 25 pass 1: tickerly vi/id/de/fr/it baked 60
# each, then the throttle hit and 16 manifests baked none). Now each round bakes ONE fresh
# story per manifest, newest first, stalest manifest first, until the pending lists, the
# per-manifest cap or the breaker end it, so every car gets its newest story before any
# manifest gets a second one.
MANIFEST_FLUSH_S = 300   # re-write manifests that gained stories after round 1, then this often

def _pub_ms(a: dict) -> int:
    try:
        return int(a.get("publishedAtMs") or 0)
    except (TypeError, ValueError):
        return 0

def plan_manifest(m: dict[str, Any]) -> dict | None:
    """Fetch the EXACT feed url the appning app reads and sort its items into confirmed
    (MP3 in R2) and pending (to synth, newest first). No synth happens here."""
    name = m["manifest"]
    phon = m["phonetics"]
    force = FORCE_APP in (name, name.split("_")[0], "all")
    try:
        r = requests.get(m["feed_url"], timeout=FEED_TIMEOUT_S)
        r.raise_for_status()
        raw_items = [a for a in r.json().get("items", []) if isinstance(a, dict)]
        items = [sanitize_article(a) for a in raw_items]
    except Exception as e:
        # Do NOT rewrite the manifest on a fetch failure — leave the last good one.
        print(f"[{name}] feed fetch failed: {e}; manifest left unchanged")
        return None
    print(f"[{name}] feed has {len(items)} items (force={force})")
    raw_by_id = {a.get("id"): a for a in raw_items if a.get("id")}
    # r1007 (BK): the rows the appning app drops (BAKER-4: low-value and template rows, profane
    # headlines) and window items older than WINDOW_MAX_AGE_MS (BAKER-3) are never baked or listed.
    now_ms = int(time.time() * 1000)
    n_drop = n_old = 0
    kept_items = []
    for a in items:
        if drops_row(a, name):
            n_drop += 1
        elif 0 < _pub_ms(a) < now_ms - WINDOW_MAX_AGE_MS:
            n_old += 1
        else:
            kept_items.append(a)
    if n_drop or n_old:
        print(f"[{name}] r1007: {n_drop} rows the app drops (low-value or profane) and {n_old} older than "
              f"{WINDOW_MAX_AGE_MS // 86400000} days: not baked, not listed")
    items = kept_items
    # Re-voice modes for this manifest: (cutover_ms, listed ids or None = every window item,
    # baked-after ms or None). An item is redone when its MP3 predates a mode's cutover and
    # the mode selects it.
    retext_modes: list[tuple[int, set | None, int | None]] = []
    # r9 (r1007 text rules): the ids whose voiced text changes; filled below, window and carry-forward.
    r9_cut = None if force else retext_cutover_ms(RETEXT_R1007_TAG)
    r9_ids: set[str] = set()
    if name.split("_")[0] in RETEXT_APPS:
        c = retext_cutover_ms()
        if c is not None:
            retext_modes.append((c, None, None))
    tgt = retext_targeted()
    if name in tgt.get("manifests", {}):
        c = retext_cutover_ms(RETEXT_TARGETED_TAG)
        if c is not None:
            retext_modes.append((c, set(tgt["manifests"][name]), int(tgt.get("generated_ms", 0))))
    # r8 priority entries of this manifest: id -> (tier, file order, done-after ms).
    prio_map: dict[str, tuple[int, int, int]] = {}
    pr_entries = retext_priority().get("entries") or []
    if any(isinstance(e, dict) and e.get("manifest") == name for e in pr_entries):
        c = retext_cutover_ms(RETEXT_PRIORITY_TAG)
        if c is not None:
            for i, e in enumerate(pr_entries):
                if isinstance(e, dict) and e.get("manifest") == name and e.get("id") and e["id"] not in prio_map:
                    prio_map[e["id"]] = (int(e.get("tier", 3)), i, int(e.get("done_after_ms") or c))
    prio: list[tuple[int, int, str, str, dict, int]] = []   # (tier, order, id, key, article, done-after)
    window: list[dict] = []
    confirmed: set[str] = set()
    pending: list[tuple[dict, str, str, bool]] = []   # (article, key, text, mp3 already in R2)
    retext_candidates: list[tuple[str, str, dict]] = []
    seen: set[str] = set()
    skipped = 0
    day = now_ms // 86400000
    idx = id_index()
    for article in items:
        aid = article.get("id")
        if not aid or aid in seen:
            continue
        # r1010 N2-3: an id that already maps to a different link is not listed or baked. It is not
        # added to "seen", so the older story (same id, its own audio) keeps its carry-forward.
        clash = idx.check(aid, article.get("articleUrl") or "", day)
        if clash is not None:
            print(f"COLLISION {aid} {clash} {(article.get('articleUrl') or '').strip()}")
            continue
        seen.add(aid)
        key = article_key(aid)
        try:
            exists = r2_exists(key)
        except Exception as e:
            print(f"[{name}] head_object failed {aid[:30]}: {e}")
            continue
        window.append(article)
        if exists and not force:
            if r9_cut is not None and r1007_voice_changed(raw_by_id.get(aid, article)):
                r9_ids.add(aid)
            if retext_modes or aid in r9_ids:
                retext_candidates.append((aid, key, article))
            if aid in prio_map:
                t, i, after = prio_map[aid]
                prio.append((t, i, aid, key, article, after))
            confirmed.add(aid)   # confirmed present
            skipped += 1
            continue
        if exists:
            confirmed.add(aid)   # FORCE re-bake: the old MP3 stays listed until the new one lands
        text = apply_phonetics(text_for(article, phon), phon)
        if len(text) < MIN_TEXT_LEN:
            if not exists:
                print(f"[{name}] skip {aid[:30]}: text too short ({len(text)})")
            continue
        pending.append((article, key, text, exists))
    prev_items: list = []
    if not force:
        try:
            prev = s3.get_object(Bucket=R2_BUCKET, Key=f"{name}.json")
            prev_items = json.loads(prev["Body"].read().decode("utf-8")).get("items", [])
        except Exception:
            prev_items = []
    # r1007 (BK, BAKER-4): one story from several outlets, or one article re-titled, is one row on
    # the car (FeedQuality.dedupeNearDuplicates on the device). An unbaked copy of a story the
    # manifest already lists (window or carry-forward), or the second of two unbaked copies, is not
    # baked: a story with an MP3 always wins over an unbaked copy, so no listed story ever gives way
    # to one that may fail to bake. Listed stories are left to the device's own pass (it already
    # hides their copies).
    if pending:
        pend_ids = {j[0]["id"] for j in pending}
        listed = set(confirmed)
        pool = [a for a in window if a["id"] in confirmed or a["id"] in pend_ids]
        for a in prev_items:
            if (isinstance(a, dict) and a.get("id") and a["id"] not in seen
                    and 0 <= now_ms - _pub_ms(a) <= CARRY_MAX_AGE_MS):
                s = sanitize_article(a)
                if not drops_row(s, name):   # finalize_manifest carries exactly these
                    listed.add(s["id"])
                    pool.append(s)
        keep = {a["id"] for a in dedupe_near_duplicates(pool, prefer=lambda a: a["id"] in listed)}
        dup = {j[0]["id"] for j in pending if not j[3] and j[0]["id"] not in keep}
        if dup:
            pending = [j for j in pending if j[0]["id"] not in dup]
            window = [a for a in window if a["id"] not in dup]
            print(f"[{name}] r1007: {len(dup)} unbaked copies of a story already listed or queued: not baked")
    pending.sort(key=lambda j: _pub_ms(j[0]), reverse=True)   # newest first
    # r9: carried stories (out of the window, still listed, <= CARRY_MAX_AGE_MS old) whose voice changes.
    if r9_cut is not None:
        for a in prev_items:
            if (isinstance(a, dict) and a.get("id") and a["id"] not in seen
                    and 0 <= now_ms - _pub_ms(a) <= CARRY_MAX_AGE_MS):
                s = sanitize_article(a)
                if not drops_row(s, name) and r1007_voice_changed(a):
                    r9_ids.add(a["id"])
                    retext_candidates.append((a["id"], article_key(a["id"]), s))
    if r9_ids:
        retext_modes.append((r9_cut, r9_ids, None))
        print(f"[{name}] r9: {len(r9_ids)} listed stories voice differently under the r1007 text rules")
    # r8 entries the car still plays from the carry-forward (out of the feed window, still in the
    # live manifest, <= CARRY_MAX_AGE_MS old; finalize_manifest keeps exactly these). Sep 26: 4 of
    # the 5 owner-flagged stories had already left the feed window, so a window-only rule would
    # never have re-voiced them. Their MP3 is in R2 by construction.
    if prio_map:
        for a in prev_items:
            if (isinstance(a, dict) and a.get("id") in prio_map and a["id"] not in seen
                    and 0 <= now_ms - _pub_ms(a) <= CARRY_MAX_AGE_MS):
                t, i, after = prio_map[a["id"]]
                prio.append((t, i, a["id"], article_key(a["id"]), sanitize_article(a), after))
    # What the car plays now: the newest confirmed story in the window or the live manifest.
    head_ms = max([_pub_ms(a) for a in window if a["id"] in confirmed]
                  + [_pub_ms(a) for a in prev_items if isinstance(a, dict)], default=0)
    return {
        "name": name, "lang": m["lang"], "tld": m["tld"], "phon": phon, "force": force,
        "window": window, "seen": seen, "confirmed": confirmed, "pending": pending,
        "fresh_total": sum(1 for j in pending if not j[3]), "prev_items": prev_items,
        "head_ms": head_ms, "retext_modes": retext_modes, "retext_candidates": retext_candidates,
        "prio": sorted(prio, key=lambda c: (c[0], c[1])), "t1_revoiced": 0,
        "skipped": skipped, "baked": 0, "fresh_baked": 0, "failed": 0, "retexted": 0,
        "dirty": False, "flushed": False, "written": False, "size": 0,
    }

def _bake_one(p: dict, job: tuple, breaker: ThrottleBreaker) -> None:
    """Synth + upload one story. It joins the manifest ONLY after a confirmed upload."""
    article, key, text, exists = job
    name, aid = p["name"], article["id"]
    try:
        mp3 = breaker.synth(text, p["lang"], p["tld"], who=name)
        upload(key, mp3)
    except Exception as e:
        p["failed"] += 1
        print(f"[{name}] bake FAILED {aid[:30]}: {e}; {'old audio kept' if exists else 'EXCLUDED from manifest'}")
        if not (is_throttle(e) or isinstance(e, BreakerOpen)):
            traceback.print_exc()
        return
    p["baked"] += 1
    if not exists:
        p["fresh_baked"] += 1
    p["confirmed"].add(aid)
    p["dirty"] = True
    print(f"[{name}] baked {aid[:40]} -> {key} ({len(mp3)} bytes)")

def bake_fresh(plans: list[dict], breaker: ThrottleBreaker) -> None:
    """Round-robin: each round bakes the newest pending story of every manifest (stalest
    manifest first). Keeps the per-manifest cap (MAX_NEW_HINDI_BAKES; FORCE ignores it)
    and stops the moment the breaker opens."""
    order = sorted(plans, key=lambda p: p["head_ms"])   # stable: rotation breaks ties
    rnd, last_flush = 0, time.monotonic()
    while not breaker.tripped:
        rnd += 1
        took = False
        for p in order:
            if breaker.tripped:
                break
            if not p["pending"] or (not p["force"] and p["baked"] >= MAX_NEW_HINDI_BAKES):
                continue
            took = True
            _bake_one(p, p["pending"].pop(0), breaker)
        if not took:
            break
        if rnd == 1 or time.monotonic() - last_flush >= MANIFEST_FLUSH_S:
            for p in plans:
                if p["dirty"]:
                    try:
                        finalize_manifest(p)
                    except Exception as e:   # main() writes it again after the fresh phase
                        print(f"[{p['name']}] manifest flush failed: {e}")
            last_flush = time.monotonic()

def finalize_manifest(p: dict) -> None:
    """Write the manifest: the confirmed window items (feed order) plus the carry-forward.
    Never an un-baked id; never a thin manifest over a good one."""
    name = p["name"]
    items = [a for a in p["window"] if a["id"] in p["confirmed"]]
    # Carry-forward union: keep the previous manifest's items whose ids rotated out
    # of the live window (MP3s confirmed in R2 by construction — see CARRY_MAX_AGE_MS
    # note). After a FORCE re-voice, carried items keep the old audio until they age
    # out (<=72h) — acceptable. Window items always win on id collision via `seen`.
    if not p["force"]:
        now_ms = int(time.time() * 1000)
        # r1007 (BK): a carried story is stored with the r1007 text (as its r9 re-voice reads it), and a
        # row the app drops (BAKER-4) is not carried. A row dropped from the window this pass is not in
        # "seen", so without the drops_row check it would come back through the carry-forward.
        carried = [
            c for c in (
                sanitize_article(a) for a in p["prev_items"]
                if isinstance(a, dict) and a.get("id") and a["id"] not in p["seen"]
                and 0 <= now_ms - int(a.get("publishedAtMs") or 0) <= CARRY_MAX_AGE_MS
            )
            if not drops_row(c, name)
        ]
        # r1116 CN-04: a high-volume outlet's rotated-out rows piled up in the carry-forward until it
        # owned the newest-80 cut (Tickerly it 88% Investing.com Italia, de 84% FinanzNachrichten).
        # Window rows are never dropped; a carried row is admitted only while its source holds fewer
        # than CARRY_SOURCE_CAP rows in the manifest (window rows count first), newest carried first.
        if carried:
            per_src: dict = {}
            for a in items:
                k = (a.get("source") or "").strip().lower()
                per_src[k] = per_src.get(k, 0) + 1
            carried.sort(key=lambda a: int(a.get("publishedAtMs") or 0), reverse=True)
            capped = []
            for a in carried:
                k = (a.get("source") or "").strip().lower()
                if per_src.get(k, 0) < CARRY_SOURCE_CAP:
                    per_src[k] = per_src.get(k, 0) + 1
                    capped.append(a)
            if len(capped) < len(carried):
                print(f"[{name}] r1116 CN-04: {len(carried) - len(capped)} carried rows over the per-source cap ({CARRY_SOURCE_CAP}) not carried")
            carried = capped
        if carried:
            items.extend(carried)
            items.sort(key=lambda a: int(a.get("publishedAtMs") or 0), reverse=True)
            del items[MAX_MANIFEST_ITEMS:]
            print(f"[{name}] carried {len(carried)} prior items forward (total {len(items)})")
    # MIN floor: a successful-but-empty/thin feed (a transient worker hiccup on a
    # quiet language) must NOT clobber the last good manifest with an empty or
    # near-empty one, which would blank or 1-item the car language section. Skip
    # the write and leave the previous good manifest in place; the next cron bake
    # retries once the feed recovers. (A healthy manifest is dozens of items.)
    if len(items) < MIN_MANIFEST_ITEMS:
        print(f"[{name}] manifest only {len(items)} items (< {MIN_MANIFEST_ITEMS}); leaving last good manifest unchanged")
        p["dirty"], p["flushed"] = False, True
        return
    write_manifest(name, items)
    p["dirty"], p["flushed"], p["written"], p["size"] = False, True, True, len(items)

def report_starved(plans: list[dict]) -> None:
    for p in plans:
        if p["fresh_total"] and not p["fresh_baked"]:
            deferred = sum(1 for j in p["pending"] if not j[3])
            _STARVED.append((p["name"], p["fresh_total"]))
            print(f"[{p['name']}] STARVED: {p['fresh_total']} fresh stories, 0 baked this pass "
                  f"({p['failed']} failed, {deferred} deferred by the 429 breaker)")

def revoice_priority(plans: list[dict], breaker: ThrottleBreaker,
                     cap: int | None = None) -> int:
    """r8 tier 1 (owner-flagged), BEFORE the fresh round-robin: at most `cap` stories
    (RETEXT_T1_MAX_PER_PASS) across all manifests, in file order. Each goes through the
    pass's breaker (one retry on a 429; the breaker opening stops it). A failure keeps the
    old audio; the entry stays pending for the next pass. Returns the number re-voiced."""
    cap = RETEXT_T1_MAX_PER_PASS if cap is None else cap
    jobs = sorted(((c, p) for p in plans for c in p.get("prio", []) if c[0] == 1),
                  key=lambda cp: cp[0][1])
    done_keys: set[str] = set()
    n = 0
    for (tier, _i, aid, key, article, after), p in jobs:
        if n >= cap or breaker.tripped:
            break
        if key in done_keys:
            continue
        mod = r2_modified_ms(key)
        if mod is None or mod >= after:
            continue   # re-voiced already (or gone): done
        rtext = apply_phonetics(text_for(article, p["phon"]), p["phon"])
        if len(rtext) < MIN_TEXT_LEN:
            continue
        try:
            upload(key, breaker.synth(rtext, p["lang"], p["tld"], who=p["name"]))
        except Exception as e:
            print(f"[{p['name']}] tier-1 re-voice FAILED {aid[:30]}: {e}; old audio kept")
            if not (is_throttle(e) or isinstance(e, BreakerOpen)):
                traceback.print_exc()
            continue
        done_keys.add(key)
        n += 1
        p["t1_revoiced"] += 1
        print(f"[{p['name']}] tier-1 re-voiced {aid[:40]} -> {key}")
    if jobs:
        print(f"[retext] tier 1: {n} re-voiced before fresh stories (cap {cap})")
    return n

def revoice(plans: list[dict], breaker: ThrottleBreaker) -> None:
    """r8 tier 1 leftovers, tier 2, tier 3, then r6/r7, AFTER every manifest is written, and
    only in a pass that saw no gTTS 429: re-voicing old stories must never spend the budget
    that fresh stories need. At most RETEXT_MAX_PER_PASS per manifest; a failure keeps the
    old audio."""
    if breaker.total_429 or breaker.tripped:
        if any(p["retext_candidates"] or p.get("prio") for p in plans):
            print(f"[retext] skipped this pass: {breaker.total_429} gTTS 429s seen; fresh stories first")
        return
    for p in plans:
        if not p["written"]:
            continue
        name = p["name"]
        # r8 entries first (tier, then file order; done-after ms), then the r6/r7 candidates.
        queue = [(aid, key, article, after) for _t, _i, aid, key, article, after in p.get("prio", [])]
        queue += [(aid, key, article, None) for aid, key, article in p["retext_candidates"]]
        tried: set[str] = set()
        for aid, key, article, prio_after in queue:
            if p["retexted"] >= RETEXT_MAX_PER_PASS:
                break
            if aid in tried:
                continue
            tried.add(aid)
            mod = r2_modified_ms(key)
            if mod is None:
                continue
            if prio_after is not None:
                if mod >= prio_after:
                    continue
            elif not any(
                mod < cut and (ids is None or aid in ids or (after is not None and mod >= after))
                for cut, ids, after in p["retext_modes"]
            ):
                continue
            rtext = apply_phonetics(text_for(article, p["phon"]), p["phon"])
            if len(rtext) < MIN_TEXT_LEN:
                continue
            try:
                upload(key, breaker.synth(rtext, p["lang"], p["tld"], who=name, retry=False))
                p["retexted"] += 1
                print(f"[{name}] re-voiced {aid[:40]} -> {key}")
            except Exception as e:
                print(f"[{name}] re-voice FAILED {aid[:30]}: {e}; old audio kept")
                if breaker.total_429 or breaker.tripped:
                    print("[retext] stopped for this pass after a gTTS 429")
                    return

def _done_line(p: dict) -> str:
    deferred = sum(1 for j in p["pending"] if not j[3])
    return (f"[{p['name']}] done: manifest={p['size']} baked={p['baked']} skipped={p['skipped']} "
            f"failed={p['failed']} deferred={deferred} (force={p['force']}) re-voiced={p['retexted']}"
            f" tier1={p.get('t1_revoiced', 0)}")

def bake_manifest(m: dict[str, Any], breaker: ThrottleBreaker | None = None) -> tuple[int, int]:
    """One manifest on its own (ad hoc runs and tests): the same plan -> fresh -> write ->
    re-voice steps main() runs across all manifests."""
    breaker = breaker or ThrottleBreaker()
    _id_index.clear()
    p = plan_manifest(m)
    save_id_index()   # r1010 N2-3
    if p is None:
        return 0, 0
    revoice_priority([p], breaker)
    bake_fresh([p], breaker)
    if p["dirty"] or not p["flushed"]:
        finalize_manifest(p)
    report_starved([p])
    revoice([p], breaker)
    print(_done_line(p))
    return p["baked"], p["skipped"]

# ---------- Soundica FM merged manifests ------------------------------------
# Aug 14 2026. Soundica FM's appning (FORVIA car) flavor is a multi-topic super
# app, but it shipped reading kpop_<lang>.json, so its car News tab could only
# ever offer K-Pop; the other categories sat empty and are now hidden by the
# app's honest-categories rule. Every missing category ALREADY has a baked
# sibling manifest in this bucket (circuitly=tech, tickerly=finance, anime,
# bollywood, kpop), so this pass just merges them into soundicafm_<lang>.json,
# stamping each item's `category` with its topic. The app buckets manifest
# articles by that field, so categories appear on the car with no app update
# once this file exists. No new synthesis happens here: component manifests
# list only ids whose MP3 is already confirmed in R2, so the merge inherits
# that guarantee for free.
#
# `entertainment` is deliberately absent: its only English sources are Google
# News queries, which are off-limits for the commercial baker path (see the
# COMMERCIAL POSTURE note in the memory doc), so the car simply does not offer
# that category.
SOUNDICA_FM_COMPONENTS: dict[str, list[tuple[str, str]]] = {
    "en": [("kpop", "kpop_en"), ("anime", "anime_en"), ("bollywood", "bollywood_en"),
           ("tech", "circuitly_en"), ("finance", "tickerly_en")],
    "es": [("kpop", "kpop_es"), ("tech", "circuitly_es"), ("finance", "tickerly_es")],
    "pt": [("kpop", "kpop_pt"), ("tech", "circuitly_pt"), ("finance", "tickerly_pt")],
    "vi": [("tech", "circuitly_vi"), ("finance", "tickerly_vi")],
    "de": [("tech", "circuitly_de"), ("finance", "tickerly_de")],
    "fr": [("tech", "circuitly_fr"), ("finance", "tickerly_fr")],
    "it": [("tech", "circuitly_it"), ("finance", "tickerly_it")],
    "id": [("finance", "tickerly_id")],
    "hi": [("bollywood", "bollywood_hi"), ("finance", "tickerly_hi")],
}
# Per-topic cap inside a merged manifest: enough for a full car shelf, small
# enough that five topics still fit a manifest the head unit parses instantly.
SOUNDICA_FM_PER_TOPIC = 20

def merge_soundicafm() -> None:
    for lang, comps in SOUNDICA_FM_COMPONENTS.items():
        merged: list[dict] = []
        seen_ids: set[str] = set()
        for topic, name in comps:
            try:
                obj = s3.get_object(Bucket=R2_BUCKET, Key=f"{name}.json")
                items = json.loads(obj["Body"].read().decode("utf-8")).get("items", [])
            except Exception as e:
                print(f"[soundicafm_{lang}] component {name} unavailable: {e}")
                continue
            items = [a for a in items if isinstance(a, dict) and a.get("id")]
            items.sort(key=lambda a: int(a.get("publishedAtMs") or 0), reverse=True)
            for a in items[:SOUNDICA_FM_PER_TOPIC]:
                if a["id"] in seen_ids:
                    continue
                seen_ids.add(a["id"])
                # The app's topic bucketing reads this field for manifest
                # articles; a component manifest's own category value (a
                # language tag on some) is not meaningful here.
                a = dict(a)
                a["category"] = topic
                merged.append(a)
        # Same thin-write guard as bake_manifest: never clobber a good merged
        # manifest with a near-empty one when components are transiently missing.
        if len(merged) < 5:
            print(f"[soundicafm_{lang}] only {len(merged)} items; leaving previous manifest unchanged")
            continue
        write_manifest(f"soundicafm_{lang}", merged)

# ---------- Main -----------------------------------------------------------

def _feed_items(url: str) -> list[dict]:
    r = requests.get(url, timeout=FEED_TIMEOUT_S)
    r.raise_for_status()
    return [sanitize_article(a) for a in r.json().get("items", []) if isinstance(a, dict)]

def retext_ids_pass(ids: list[str]) -> int:
    """workflow_dispatch retext_ids: re-voice EXACTLY these ids, one pass. No fresh bakes, no
    manifest writes (a re-voice replaces the audio under the same key, which the manifests
    already list). Each id is voiced once, from the first manifest (MANIFESTS order) whose live
    feed window holds it, else whose live manifest carries it, with that manifest's language and
    table; ids in neither are reported. The r8 cutover is set first, so a forced story counts as done for the priority
    list. Every synth goes through the 429 breaker. Exit 1 on a failed synth or an unknown id
    (no MP3 anywhere); an id that left every window is a notice (no car plays it)."""
    started = time.monotonic()
    breaker = ThrottleBreaker()
    want = list(dict.fromkeys(ids))
    print(f"[retext_ids] one-shot re-voice of {len(want)} ids: {', '.join(want)}")
    if retext_priority().get("entries"):
        retext_cutover_ms(RETEXT_PRIORITY_TAG)
    found: dict[str, tuple[dict, dict]] = {}
    for m in MANIFESTS:
        if len(found) == len(want):
            break
        try:
            items = _feed_items(m["feed_url"])
        except Exception as e:
            print(f"[retext_ids] [{m['manifest']}] feed fetch failed: {e}")
            continue
        for a in items:
            aid = a.get("id")
            if aid in want and aid not in found:
                found[aid] = (m, a)
    # Then the live manifests: a story that left the feed window is still played by the car from
    # the carry-forward, with the same article fields.
    for m in MANIFESTS:
        if len(found) == len(want):
            break
        try:
            obj = s3.get_object(Bucket=R2_BUCKET, Key=f"{m['manifest']}.json")
            items = json.loads(obj["Body"].read().decode("utf-8")).get("items", [])
        except Exception as e:
            print(f"[retext_ids] [{m['manifest']}] manifest read failed: {e}")
            continue
        for a in items:
            aid = a.get("id") if isinstance(a, dict) else None
            if aid in want and aid not in found:
                found[aid] = (m, sanitize_article(a))
    voiced, failed, missing = [], [], []
    for aid in want:
        if aid not in found:
            missing.append(aid)
            print(f"[retext_ids] {aid}: not in any feed window or live manifest; skipped")
            continue
        m, article = found[aid]
        key = article_key(aid)
        text = apply_phonetics(text_for(article, m["phonetics"]), m["phonetics"])
        if len(text) < MIN_TEXT_LEN:
            failed.append(aid)
            print(f"[retext_ids] [{m['manifest']}] {aid}: text too short ({len(text)}); skipped")
            continue
        try:
            upload(key, breaker.synth(text, m["lang"], m["tld"], who=m["manifest"]))
        except Exception as e:
            failed.append(aid)
            print(f"[retext_ids] [{m['manifest']}] {aid}: re-voice FAILED: {e}; old audio kept")
            if not (is_throttle(e) or isinstance(e, BreakerOpen)):
                traceback.print_exc()
            continue
        voiced.append(aid)
        print(f"[retext_ids] [{m['manifest']}] re-voiced {aid} -> {key}")
    # Sep 26 2026 (run 36233549008): a story can age out of every feed window AND every live
    # manifest between the id list being built and the dispatch. It has an MP3 in R2 (it was
    # voiced once) but no car plays it any more, so there is nothing to re-voice: a notice, not
    # a red run that mails the owner. An id with no MP3 at all never existed (a typo): red.
    aged, unknown = [], []
    for aid in missing:
        try:
            (aged if r2_exists(article_key(aid)) else unknown).append(aid)
        except Exception:
            unknown.append(aid)   # cannot tell: fail closed
    if aged:
        print(f"::notice::retext_ids: {len(aged)} id(s) left every window (no car plays them), "
              f"nothing to re-voice: {', '.join(aged)}")
    print(f"\nSummary: retext_ids voiced {len(voiced)}/{len(want)}; failed={failed or 0}; "
          f"left every window={aged or 0}; unknown id={unknown or 0}; "
          f"{time.monotonic() - started:.1f}s, "
          f"gTTS 429s={breaker.total_429}, synth attempts={breaker.attempts}, "
          f"breaker={'OPEN' if breaker.tripped else 'closed'}")
    return 1 if failed or unknown else 0

def main() -> int:
    if RETEXT_IDS:
        return retext_ids_pass(RETEXT_IDS)
    started = time.monotonic()
    _STARVED.clear()
    _id_index.clear()   # r1010 N2-3: read the id index fresh each pass
    breaker = ThrottleBreaker()   # one per pass: every gTTS call of this pass goes through it
    # Manifest passes FIRST: the appning app reads these R2 manifests directly.
    # Each lists ONLY ids whose MP3 is confirmed in R2, so the car never 404s,
    # regardless of which Cloudflare colo the baker vs the car hit.
    # Jul 11 2026 — rotate the starting manifest each run so late-list apps
    # (tickerly, 9 manifests at the tail) get first claim on the gTTS/time
    # budget as often as the early ones; a fixed order starved them.
    # Sep 26 2026 (BK): the rotation is now only the tie-break; bake_fresh() orders each
    # round stalest manifest first and bakes one story per manifest per round.
    off = int(time.time() // 1800) % len(MANIFESTS)
    plans: list[dict] = []
    for m in MANIFESTS[off:] + MANIFESTS[:off]:
        # One manifest crashing must not kill the rest of the run (the Jul 2 2026
        # surrogate crash at circuitly_pt silently skipped every tickerly pass).
        try:
            p = plan_manifest(m)
        except Exception as e:
            print(f"[{m['manifest']}] manifest pass CRASHED: {e}; continuing with next app")
            traceback.print_exc()
            continue
        if p is not None:
            plans.append(p)
    save_id_index()   # r1010 N2-3
    # r8 tier 1 BEFORE the fresh round-robin: the owner is listening to these stories now.
    try:
        revoice_priority(plans, breaker)
    except Exception as e:
        print(f"[retext] tier-1 re-voice CRASHED: {e}; continuing with fresh stories")
        traceback.print_exc()
    try:
        bake_fresh(plans, breaker)
    except Exception as e:
        print(f"[fresh] round-robin CRASHED: {e}; writing the manifests with what is confirmed")
        traceback.print_exc()
    for p in plans:
        if p["dirty"] or not p["flushed"]:
            try:
                finalize_manifest(p)
            except Exception as e:
                print(f"[{p['name']}] manifest write CRASHED: {e}; continuing with next app")
                traceback.print_exc()
    report_starved(plans)
    # Soundica FM merged manifests right after the component manifests are written (before
    # the re-voice, which changes audio, not manifests). Pure R2 reads + one write per
    # language; never bakes.
    try:
        merge_soundicafm()
    except Exception as e:
        print(f"[soundicafm] merge pass CRASHED: {e}; component manifests unaffected")
        traceback.print_exc()
    try:
        revoice(plans, breaker)
    except Exception as e:
        print(f"[retext] re-voice CRASHED: {e}; manifests unaffected")
        traceback.print_exc()
    for p in plans:
        print(_done_line(p))
    total_baked = sum(p["baked"] for p in plans)
    total_skipped = sum(p["skipped"] for p in plans)
    # All apps are now manifest-driven (the appning app reads the R2 manifest, not
    # broad per-category baking). Skip the broad APPS loop in normal runs to avoid
    # wasted synth + gTTS rate-limit pressure; still runnable via FORCE_APP=<slug>/all.
    for app in APPS:
        if FORCE_APP in (app["slug"], "all"):
            b, s = bake_app(app, breaker)
            total_baked += b
            total_skipped += s
    elapsed = time.monotonic() - started
    print(f"\nSummary: {total_baked} baked, {total_skipped} already-cached, {elapsed:.1f}s, "
          f"gTTS 429s={breaker.total_429}, synth attempts={breaker.attempts}, "
          f"breaker={'OPEN' if breaker.tripped else 'closed'}")
    if _STARVED:
        print("STARVED manifests (fresh stories, none baked): " + ", ".join(f"{n} ({c} fresh)" for n, c in _STARVED))
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
