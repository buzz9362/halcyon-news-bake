"""Cast snapshot builder: roster -> per-language podcast snapshots for the news apps' cast tabs.

Contract: App Market Submission/_catalog_state/round_2026-12-09_cast/DESIGN.md, sections 3.1 to 3.3.

  python cast/cast_snapshot.py --roster cast/rosters/kpop-today.cast.json --out out/        # local files
  python cast/cast_snapshot.py --roster cast/rosters/kpop-today.cast.json --publish          # R2
  python cast/cast_snapshot.py --roster cast/rosters/kpop-today.cast.json --seed-dir DIR    # app assets
  python cast/cast_snapshot.py --selftest

Each language file passes its own gate before it is written or published. A language that fails
keeps its previous file (the manifest keeps pointing at it) and the exit code is non-zero.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import html
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "SoundicaCastSnapshot/1.0 (+https://soundica.app)"
TIMEOUT_S = 20
FEED_CAP = 3 * 1024 * 1024
PARALLEL = 6
ATTEMPTS = 2
DEFAULT_EPISODES = 20       # episodes per show for the first DEFAULT_TOP shows of a language file
DEFAULT_TAIL_EPISODES = 10  # episodes per show after that (owner ruling Dec 10: keeps the file bounded)
DEFAULT_TOP = 30
MAX_FILE_BYTES = 1_500_000  # uncompressed language file ceiling (owner ruling Dec 10)
DESC_MAX = 180
MIN_TITLE = 4
MIN_SHARE = 0.60
CARRY_DAYS = 14
RETIRE_DAYS = 2
DAY_MS = 86_400_000

ID_RE = re.compile(r"^[a-z0-9-]{2,40}$")
DATA_RE = re.compile(r"^[a-z]{2,3}\.[0-9a-f]{12}\.json$")
AUDIO_EXT = re.compile(r"\.(mp3|m4a|aac|mp4a|ogg|oga|opus|wav|flac)(\?|$)", re.I)

# ---------------------------------------------------------------- text hygiene

_TAG = re.compile(r"<[^>]*>")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f​-‏  ‪-‮⁠-⁤﻿]")
_WS = re.compile(r"\s+")
# PII patterns. URLs go first so an email-like "user@host" inside a URL is not split in two.
PII_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"')\]]+", re.I)
PII_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# "@ name" (space after the at sign) is a handle written to dodge link detection
# (only a long single token, so "BTS @ Coachella" survives)
PII_HANDLE = re.compile(r"(?<![\w.@])(?:@[A-Za-z0-9_](?:[A-Za-z0-9_.]*[A-Za-z0-9_])?|@ [A-Za-z0-9_.]{12,})")
_PHONE_CAND = re.compile(r"(?<![\w])\+?\(?\d[\d\s().-]{7,}\d(?![\w])")
# Bare domains such as "patreon.com/show" are links too.
PII_DOMAIN = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|fm|me|co|ly|ee|app|tv|link|bio|page|ke)(?:/[^\s]*)?\b", re.I)


def _phone_spans(s: str):
    out = []
    for m in _PHONE_CAND.finditer(s):
        digits = sum(ch.isdigit() for ch in m.group(0))
        # 9 to 15 digits is a phone number; 8 or fewer is a date such as 2026.12.08 or a year range
        if 9 <= digits <= 15:
            out.append(m.span())
    return out


def pii_hits(s: str) -> list[str]:
    """Detector used by the gate: every PII-looking run left in a text field."""
    hits = []
    for rx in (PII_URL, PII_EMAIL, PII_HANDLE, PII_DOMAIN):
        hits += [m.group(0) for m in rx.finditer(s)]
    hits += [s[a:b] for a, b in _phone_spans(s)]
    return hits + release_pii_hits(s)


# ---- Release-gate PII patterns, VENDORED (keep identical; tests/test_cast_snapshot.py checks them
# against the originals when they are present on the machine). The bundled seed of an OEM build is
# scanned by these patterns, and the builder runs on GitHub where the tool files are not present, so
# the builder carries its own copy and refuses any file they would flag.
# Source 1: App Market Submission/_catalog_state/tools/pii_lib.py (PII, ALLOW, scan_text)
REL_PII = re.compile('[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]*|[A-Za-z]:[\\\\/]Users[\\\\/]|[A-Za-z]:[\\\\/]Users', re.I)
REL_ALLOW = ("validator@archive.org", "malware@archive.org", "admin@soundica.app")
# Source 2: App Market Submission/_catalog_state/tools/gate_appning_aug17.py (EMAIL_RE, REAL_TLDS,
# EMAIL_ALLOW_DOMAINS, EMAIL_ALLOW_EXACT, PARTIAL_EMAIL_RE, NEEDLES). The needles are personal data
# and this file is published, so they are carried as digests only (REL_NEEDLES below).
REL_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+([A-Za-z]{2,24})")
REL_REAL_TLDS = {
    "com","org","net","edu","gov","mil","int","info","biz","io","co","me","tv","app","dev","xyz",
    "email","live","online","site","cloud","de","fr","ca","uk","jp","kr","in","au","nl","se","es",
    "it","ru","br","ch","at","be","dk","fi","no","pl","pt","cz","hu","gr","ie","nz","za","mx","ar",
    "cl","tr","ua","il","hk","tw","sg","my","th","vn","id","ph","eu","us",
}
REL_EMAIL_ALLOW_DOMAINS = ("soundica.app", "halcyonaudio.com")
REL_EMAIL_ALLOW_EXACT = ()
REL_PARTIAL_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{2,64}@[A-Za-z0-9._-]{2,}")
# The same gate's NEEDLES (case-sensitive byte strings, searched in utf-8 and utf-16le) are vendored
# as (first two bytes, length, sha256) so this public file does not carry them: a needle hits where
# a slice with that prefix and length hashes to the digest. Dec 10: "OneDrive" (one of the needles)
# in a tech podcast's episode text would have failed the gate on the circuitly seed.
REL_NEEDLES = (
    (b"bu", 5, "113016c508a7e84ac1960646f398e0e73222dc80892c126ab14cea28a1378d20"),
    (b"bu", 8, "68ee929078ebdee6434ab1e710ca4552b63553aea09723555d0d2719d2641e8b"),
    (b"bc", 10, "ff00a20080f72cee69e280b5acae08e257e4f68b63b4eb82dba6584d558060a9"),
    (b"On", 8, "8a7a54d38f1a7e32e432cdd4defa812a03c7cd74bd291ed8a8eac8f24a9f0c68"),
    (b"CH", 12, "a801bd95d9862710088cc35a9a2f1e3aad45bbf64dad1311f9e09273c3f48040"),
    (b"So", 6, "658c4eae771b3d3dc37d9e17e9a995ccabad918ed1b5c19a50f0e3aa1bf44566"),
)
# ---- end of vendored patterns


def needle_hits(data: bytes) -> list[str]:
    """The OEM gate's owner-needle scan over raw bytes, in utf-8 and utf-16le. Returns labels only
    ("needle#k"), never the matched text."""
    out = []
    for k, (prefix, n, digest) in enumerate(REL_NEEDLES):
        for enc_prefix, step in ((prefix, 1), (prefix.decode("ascii").encode("utf-16le"), 2)):
            size = n * step
            start = data.find(enc_prefix)
            while start >= 0:
                piece = data[start:start + size]
                if step == 2:
                    try:
                        piece = piece.decode("utf-16le").encode("ascii")
                    except (UnicodeDecodeError, UnicodeEncodeError):
                        piece = b""
                if len(piece) == n and hashlib.sha256(piece).hexdigest() == digest:
                    out.append("needle#%d" % k)
                start = data.find(enc_prefix, start + 1)
    return out


def _rel_allowed(addr: str) -> bool:
    low = addr.lower()
    return low in REL_EMAIL_ALLOW_EXACT or any(low.endswith("@" + d) or low.endswith("." + d) for d in REL_EMAIL_ALLOW_DOMAINS)


# No vendored pattern can match across a character outside this set, and none has a lookaround or
# anchor, so scanning the pieces between such characters finds exactly the same matches. It also
# keeps the scan linear: REL_PII's unbounded run backtracks quadratically over a long word with no "@".
_REL_SPLIT = re.compile(r"[^A-Za-z0-9._%+\-@:\\/]+")


def release_pii_hits(text: str) -> list[str]:
    """What the release gates report for this text: pii_lib.scan_text, then the OEM gate's full and
    partial email scans, applied the same way (same allow lists, same skips)."""
    hits = []
    for piece in _REL_SPLIT.split(text):
        has_at = "@" in piece
        if not has_at and "users" not in piece.lower():
            continue
        hits += [m.group(0) for m in REL_PII.finditer(piece)
                 if m.group(0) not in REL_ALLOW and not m.group(0).startswith("http")]
        if not has_at:
            continue
        for m in REL_EMAIL_RE.finditer(piece):
            if m.group(1).lower() in REL_REAL_TLDS and not _rel_allowed(m.group(0)):
                hits.append(m.group(0))
        hits += [m.group(0) for m in REL_PARTIAL_EMAIL_RE.finditer(piece) if not _rel_allowed(m.group(0))]
    return hits + needle_hits(text.encode("utf-8"))


def release_pii_hits_bytes(body: bytes) -> list[str]:
    """The OEM gate decodes every text entry as utf-8 AND utf-16le (Android stores strings either way),
    and searches its needles in the raw bytes in both encodings."""
    out = needle_hits(body)
    for enc in ("utf-8", "utf-16le"):
        out += release_pii_hits(body.decode(enc, errors="ignore"))
    return out


# A social handle in a title or name keeps the name and loses the "@" ("ft. @artist" and "ft.@artist"
# become "ft. artist"); the person is credited, the token no longer reads as an address to the gates.
_AT_GLUED = re.compile(r"(?<=\S)@(?=[A-Za-z0-9_])")
# "@ name" with a space is a handle only as a long single token (same rule as PII_HANDLE), so
# "Live @ Seoul" keeps its at sign; the release patterns need a character glued to the "@" anyway.
_AT_LEAD = re.compile(r"@(?=[A-Za-z0-9_])|@ (?=[A-Za-z0-9_.]{12,})")


def dehandle(s: str) -> str:
    if "@" not in s:
        return s
    return _AT_LEAD.sub("", _AT_GLUED.sub(" ", s))


_MARK = "\x00"  # stands in for a removed token until the dangling-phrase pass has run
_SENT_SPLIT = re.compile(r"(?<=[.!?\u2026])\s+")
_ENDS_WITH_MARK = re.compile(r"\x00[\s\W]*$")
MIN_TRIMMED = 20


def scrub_pii(s: str, trim_dangling: bool = False, keep_handles: bool = False) -> str:
    """Removes links, emails, handles, domains and phone numbers. keep_handles (titles, names):
    a handle keeps its name and loses the "@" instead of being removed."""
    s = PII_URL.sub(" " + _MARK + " ", s)
    s = PII_EMAIL.sub(" " + _MARK + " ", s)
    if keep_handles:
        s = dehandle(s)
    s = PII_HANDLE.sub(" " + _MARK + " ", s)
    # what the release gates still read as an address: a truncated email ("name@gma") or a handle
    # glued to a word ("ft.@artist"), which the two patterns above do not see
    s = REL_PARTIAL_EMAIL_RE.sub(" " + _MARK + " ", s)
    s = REL_PII.sub(lambda m: m.group(0) if m.group(0) in REL_ALLOW else " " + _MARK + " ", s)
    s = PII_DOMAIN.sub(" " + _MARK + " ", s)
    for a, b in reversed(_phone_spans(s)):
        s = s[:a] + " " + _MARK + " " + s[b:]
    plain = tidy(s.replace(_MARK, " "))
    if not trim_dangling or _MARK not in s:
        return plain
    # A sentence that ended in a removed token ("Mail us at <email>", "Follow us on <url>") is a
    # dangling fragment: drop that sentence, unless the text would fall under MIN_TRIMMED chars.
    kept = [seg for seg in _SENT_SPLIT.split(s) if not _ENDS_WITH_MARK.search(seg)]
    trimmed = tidy(" ".join(kept).replace(_MARK, " "))
    return trimmed if len(trimmed) >= MIN_TRIMMED else plain


def is_latin_letter(ch: str) -> bool:
    if ch in "ªº":  # Portuguese/Spanish ordinal indicators (1a, no)
        return True
    try:
        return unicodedata.name(ch).startswith("LATIN")
    except ValueError:
        return False


# Scripts a roster may allow beside Latin (top-level "allowScripts") in episode t/d and show desc.
# Show title and publisher stay Latin-only always. Letters, marks, digits and punctuation of the
# listed blocks are kept; everything else follows the Latin rule unchanged.
SCRIPT_RANGES = {
    "Devanagari": ((0x0900, 0x097F), (0xA8E0, 0xA8FF), (0x1CD0, 0x1CFF)),  # Devanagari, Extended, Vedic Extensions
}


def roster_allow(roster: dict | None) -> tuple:
    """The roster's allowed extra scripts (known names only; validate_roster refuses unknown ones)."""
    v = (roster or {}).get("allowScripts") or ()
    return tuple(sorted(x for x in v if isinstance(x, str) and x in SCRIPT_RANGES)) if isinstance(v, list) else ()


def in_allowed_script(ch: str, allow=()) -> bool:
    if not allow:
        return False
    o = ord(ch)
    return any(a <= o <= b for sc in allow for a, b in SCRIPT_RANGES.get(sc, ()))


def _non_latin_punct(ch: str) -> bool:
    o = ord(ch)
    # CJK symbols and brackets, kana/hangul compatibility, CJK compat forms, halfwidth/fullwidth forms
    return (0x2E80 <= o <= 0x9FFF) or (0xAC00 <= o <= 0xD7FF) or (0xF900 <= o <= 0xFAFF) \
        or (0xFE30 <= o <= 0xFE4F) or (0xFF00 <= o <= 0xFFEF) or (0xA000 <= o <= 0xABFF)


def non_latin_letters(s: str, allow=()) -> list[str]:
    return [ch for ch in s if unicodedata.category(ch).startswith("L") and not is_latin_letter(ch)
            and not in_allowed_script(ch, allow)]


def latin_only(s: str, allow=()) -> str:
    """Removes letters outside the Latin script (and the `allow` scripts), their combining marks and their punctuation."""
    out = []
    dropped_prev = False
    for ch in s:
        o = ord(ch)
        if 0xFF01 <= o <= 0xFF5E:  # fullwidth ASCII becomes plain ASCII
            ch = chr(o - 0xFEE0)
        cat = unicodedata.category(ch)
        if in_allowed_script(ch, allow):
            keep = True
        elif cat.startswith("L"):
            keep = is_latin_letter(ch)
        elif cat.startswith("M"):
            keep = not dropped_prev
        elif cat == "Nd":
            keep = ch.isascii()
        else:
            keep = not _non_latin_punct(ch)
        if keep:
            out.append(ch)
            if not cat.startswith("M"):
                dropped_prev = False
        else:
            if not cat.startswith("M"):
                dropped_prev = True
    return tidy("".join(out))


_EMPTY_BRACKETS = re.compile(r"[\(\[\{]\s*[\)\]\}]")
_DANGLING = re.compile(r"(?:\s*[|:/,;\-]\s*)+$")
_LEADING = re.compile(r"^(?:\s*[|:/,;\-!?.·]\s*)+")
_DOUBLE_SEP = re.compile(r"\s*\|\s*(?:\|\s*)+")
_REPEAT_COMMA = re.compile(r",(?:\s*,)+")
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([,.;!?](?:\s|$))")
_COMMA_BEFORE_PUNCT = re.compile(r",\s*([.!?;:)\]}])")
_OPEN_THEN_COMMA = re.compile(r"([(\[{])\s*,\s*")

# The app family shows no em or en dashes (class_scan EM_DASH). En dash, em dash, horizontal bar.
# Escapes, not literal characters, so this source file passes the same no-dash scan.
DASHES = "\u2013\u2014\u2015"
_D = "\u2013\u2014\u2015"
_DASH_RANGE = re.compile(r"(?<=\d)\s*[%s]+\s*(?=\d)" % _D)
_DASH_EDGE = re.compile(r"^[\s%s]+|[\s%s]+$" % (_D, _D))
# a dash right after a sentence or clause mark adds nothing ("Wait: <dash> yes" -> "Wait: yes")
_DASH_AFTER_PUNCT = re.compile(r"(?<=[,;:.!?])\s*[%s][\s%s]*" % (_D, _D))
_DASH_AFTER_OPEN = re.compile(r"(?<=[(\[{])\s*[%s][\s%s]*" % (_D, _D))
_DASH_RUN = re.compile(r"\s*[%s][\s%s]*" % (_D, _D))


def fold_dashes(s: str) -> str:
    """2019<en dash>2021 -> 2019-2021; leading/trailing dash dropped; any other dash run -> ", "."""
    if not any(c in s for c in DASHES):
        return s
    s = _DASH_RANGE.sub("-", s)
    s = _DASH_EDGE.sub("", s)
    s = _DASH_AFTER_PUNCT.sub(" ", s)
    s = _DASH_AFTER_OPEN.sub("", s)
    return _DASH_RUN.sub(", ", s)


def tidy(s: str) -> str:
    s = _WS.sub(" ", fold_dashes(s))
    prev = None
    while prev != s:
        prev = s
        s = _EMPTY_BRACKETS.sub("", s)
        s = _DOUBLE_SEP.sub(" | ", s)
        # removed tokens leave "Music, , Podbean" and "Daebak , a word": close the gaps
        s = _REPEAT_COMMA.sub(",", s)
        s = _SPACE_BEFORE_PUNCT.sub(r"\1", s)
        s = _COMMA_BEFORE_PUNCT.sub(r"\1", s)
        s = _OPEN_THEN_COMMA.sub(r"\1", s)
        s = _WS.sub(" ", s).strip()
    s = _DANGLING.sub("", s)
    s = _LEADING.sub("", s)
    return s.strip()


def plain_text(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw
    # entities can wrap markup (&lt;p&gt;), so decode, strip tags, decode again
    for _ in range(2):
        s = html.unescape(s)
        s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>", " ", s)
        s = _TAG.sub(" ", s)
    s = _CTRL.sub("", s)
    s = s.replace(" ", " ")
    return _WS.sub(" ", s).strip()


def clip_words(s: str, n: int = DESC_MAX) -> str:
    if len(s) <= n:
        return s
    cut = s[: n - 1]
    sp = cut.rfind(" ")
    if sp >= n // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;:-|.") + "…"


def clean_title(raw: str | None, allow=()) -> str:
    return latin_only(scrub_pii(plain_text(raw), keep_handles=True), allow)


def clean_name(raw: str | None) -> str:
    """Roster show title and publisher: curated text, so only a handle's "@" and an email go
    (a domain in a show name such as "Soompi.com" is part of the name and is left to the gate)."""
    s = tidy(raw or "")
    if "@" not in s:
        return s
    s = PII_EMAIL.sub(" ", s)
    s = dehandle(s)
    s = REL_PARTIAL_EMAIL_RE.sub(" ", s)
    s = REL_PII.sub(lambda m: m.group(0) if m.group(0) in REL_ALLOW else " ", s)
    return tidy(s)


# Host boilerplate that carries no episode information (and mostly links, which the scrub removes anyway)
_BOILER = re.compile(r"(?i)(hosted on acast\.?\s*see acast\.com/privacy[^.]*\.?|see acast\.com/privacy[^.]*\.?"
                     r"|support this podcast:?|send in a voice message:?|become a supporter of this podcast:?"
                     r"|listen ad-free[^.]*\.?|privacy policy:?|learn more about your ad choices\.?[^.]*\.?)")


def clean_desc(raw: str | None, allow=()) -> str:
    return clip_words(latin_only(scrub_pii(_BOILER.sub(" ", plain_text(raw)), trim_dangling=True), allow))


SHOW_DESC_MAX = 300
SHOW_DESC_MIN = 20


def clean_show_desc(raw: str | None, allow=()) -> str:
    """Channel description for the show page: same hygiene as episode text, 300 chars, "" when too thin."""
    t = latin_only(scrub_pii(_BOILER.sub(" ", plain_text(raw)), trim_dangling=True), allow)
    if len(t) < SHOW_DESC_MIN:
        return ""
    return clip_words(t, SHOW_DESC_MAX)

# ---------------------------------------------------------------- parsing


def parse_duration(v: str | None) -> int:
    if not v:
        return 0
    v = v.strip()
    try:
        if ":" in v:
            parts = [float(p) for p in v.split(":")]
            if len(parts) > 3 or any(p < 0 for p in parts):
                return 0
            sec = 0.0
            for p in parts:
                sec = sec * 60 + p
        else:
            sec = float(v)
    except ValueError:
        return 0
    sec = int(sec)
    return sec if 0 < sec < 48 * 3600 else 0


_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}")


def parse_date_ms(v: str | None) -> int:
    if not v:
        return 0
    v = v.strip()
    d = None
    try:
        d = parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        d = None
    if d is None and _ISO.match(v):
        try:
            d = dt.datetime.fromisoformat(v.replace("Z", "+00:00").replace(" ", "T", 1))
        except ValueError:
            try:
                d = dt.datetime.strptime(v[:10], "%Y-%m-%d")
            except ValueError:
                d = None
    if d is None:
        return 0
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    ms = int(d.timestamp() * 1000)
    return ms if ms > 0 else 0


def https_url(u: str | None) -> str:
    u = (html.unescape(u or "")).strip()
    if u.startswith("//"):
        u = "https:" + u
    elif u.lower().startswith("http://"):
        u = "https://" + u[7:]
    if not u.lower().startswith("https://") or any(c.isspace() for c in u):
        return ""
    return u


def _truthy_explicit(v: str | None) -> bool:
    return (v or "").strip().lower() in ("yes", "true", "explicit")


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _ns(tag) -> str:
    return tag[1:].split("}", 1)[0] if isinstance(tag, str) and tag.startswith("{") else ""


def _is_itunes(tag) -> bool:
    return "itunes" in _ns(tag).lower()


def _item_from_et(el) -> dict:
    it = {"title": "", "desc": "", "guid": "", "pub": "", "dur": "", "explicit": "", "enclosures": []}
    desc_candidates = {}
    for ch in el:
        ln = _local(ch.tag)
        txt = "".join(ch.itertext()) if len(ch) else (ch.text or "")
        if ln == "title" and not _is_itunes(ch.tag) and not it["title"]:
            it["title"] = txt
        elif ln == "title" and _is_itunes(ch.tag) and not it["title"]:
            it["title"] = txt
        elif ln == "description":
            desc_candidates.setdefault("description", txt)
        elif ln == "summary" and _is_itunes(ch.tag):
            desc_candidates.setdefault("summary", txt)
        elif ln == "encoded":
            desc_candidates.setdefault("encoded", txt)
        elif ln == "guid":
            it["guid"] = txt.strip()
        elif ln in ("pubDate", "date", "published") and not it["pub"]:
            it["pub"] = txt
        elif ln == "duration" and _is_itunes(ch.tag):
            it["dur"] = txt
        elif ln == "explicit" and _is_itunes(ch.tag):
            it["explicit"] = txt
        elif ln == "enclosure":
            it["enclosures"].append({"url": ch.get("url") or "", "type": ch.get("type") or ""})
    it["desc"] = desc_candidates.get("description") or desc_candidates.get("summary") or desc_candidates.get("encoded") or ""
    return it


def _parse_et(data: bytes) -> dict:
    root = ET.fromstring(data)
    chan = root.find("channel")
    if chan is None:
        chan = next((e for e in root.iter() if _local(e.tag) == "channel"), None)
    if chan is None:
        raise ValueError("no channel")
    out = {"explicit": "", "title": "", "desc": "", "items": [], "image": ""}
    descs = {}
    images = {}
    for ch in chan:
        ln = _local(ch.tag)
        # channel cover: itunes:image href first, then RSS <image><url>
        if ln == "image" and _is_itunes(ch.tag):
            images.setdefault("itunes", (ch.get("href") or "").strip())
        elif ln == "image":
            u = next((x for x in ch if _local(x.tag) == "url"), None)
            if u is not None:
                images.setdefault("rss", (u.text or "").strip())
        # plain <description>, or itunes:summary / itunes:subtitle
        if ln in ("description", "summary", "subtitle") and ln not in descs and (ln == "description") != _is_itunes(ch.tag):
            descs[ln] = "".join(ch.itertext())
        if ln == "explicit" and _is_itunes(ch.tag):
            out["explicit"] = ch.text or ""
        elif ln == "title" and not _is_itunes(ch.tag):
            out["title"] = ch.text or ""
        elif ln == "item":
            out["items"].append(_item_from_et(ch))
    out["desc"] = descs.get("description") or descs.get("summary") or descs.get("subtitle") or ""
    out["image"] = images.get("itunes") or images.get("rss") or ""
    return out


_RX_ITEM = re.compile(r"<item[\s>].*?</item>", re.S | re.I)


def _rx_tag(s: str, names) -> str:
    for n in names:
        m = re.search(r"<%s(?:\s[^>]*)?>(.*?)</%s\s*>" % (re.escape(n), re.escape(n)), s, re.S | re.I)
        if m:
            v = m.group(1).strip()
            cd = re.fullmatch(r"<!\[CDATA\[(.*)\]\]>", v, re.S)
            return cd.group(1) if cd else v
    return ""


def _rx_attr(tag: str, name: str) -> str:
    m = re.search(r'\b%s\s*=\s*"([^"]*)"' % name, tag) or re.search(r"\b%s\s*=\s*'([^']*)'" % name, tag)
    return m.group(1) if m else ""


def _parse_rx(text: str) -> dict:
    """Tolerant fallback for broken or truncated XML: complete <item> blocks only."""
    if not re.search(r"<(rss|channel|feed)[\s>]", text, re.I):
        raise ValueError("not a feed")
    head = re.split(r"<item[\s>]", text, 1, flags=re.I)[0]
    out = {"explicit": _rx_tag(head, ["itunes:explicit"]), "title": _rx_tag(head, ["title"]),
           "desc": _rx_tag(head, ["description"]) or _rx_tag(head, ["itunes:summary"]) or _rx_tag(head, ["itunes:subtitle"]),
           "items": []}
    it_img = re.search(r"<itunes:image\b[^>]*>", head, re.I)
    rss_img = re.search(r"<image(?:\s[^>]*)?>(.*?)</image\s*>", head, re.S | re.I)
    out["image"] = html.unescape(_rx_attr(it_img.group(0), "href") if it_img else "") \
        or html.unescape(_rx_tag(rss_img.group(1), ["url"]) if rss_img else "")
    for blk in _RX_ITEM.findall(text):
        encs = [{"url": html.unescape(_rx_attr(t, "url")), "type": _rx_attr(t, "type")}
                for t in re.findall(r"<enclosure\b[^>]*>", blk, re.I)]
        title = _rx_tag(blk, ["title", "itunes:title"])
        out["items"].append({
            "title": title,
            "desc": _rx_tag(blk, ["description", "itunes:summary", "content:encoded"]),
            "guid": html.unescape(_rx_tag(blk, ["guid"])).strip(),
            "pub": _rx_tag(blk, ["pubDate", "dc:date"]),
            "dur": _rx_tag(blk, ["itunes:duration"]),
            "explicit": _rx_tag(blk, ["itunes:explicit"]),
            "enclosures": encs,
        })
    return out


def parse_feed(data: bytes) -> dict:
    try:
        feed = _parse_et(data)
        feed["parser"] = "et"
        return feed
    except (ET.ParseError, ValueError):
        text = data.decode("utf-8", "replace")
        feed = _parse_rx(text)
        feed["parser"] = "rx"
        return feed


def _audio_enclosure(encs: list[dict]) -> str:
    for e in encs:
        t = (e.get("type") or "").lower()
        url = e.get("url") or ""
        if t.startswith("audio/") or ((t in ("", "application/octet-stream", "binary/octet-stream")) and AUDIO_EXT.search(url)):
            return url
    return ""


def episodes_from_feed(feed: dict, max_eps: int, now_ms: int, report: list | None = None, allow=()) -> list[dict]:
    eps, seen_g, seen_u = [], set(), set()
    for order, it in enumerate(feed["items"]):
        u = https_url(_audio_enclosure(it.get("enclosures") or []))
        if not u:
            continue
        t = clean_title(it.get("title"), allow)
        if len(t) < MIN_TITLE:
            continue
        ms = parse_date_ms(it.get("pub"))
        if ms > now_ms + 2 * DAY_MS:  # scheduled for the future: not out yet
            continue
        g = plain_text(it.get("guid")) or u
        if g in seen_g or u in seen_u:
            continue
        seen_g.add(g); seen_u.add(u)
        ep = {"g": g[:300], "t": t, "d": clean_desc(it.get("desc"), allow), "u": u, "ms": ms, "s": parse_duration(it.get("dur"))}
        # owner ruling Dec 10: explicit items stay and carry an E mark; the key is omitted when false (smaller file)
        if _truthy_explicit(it.get("explicit")):
            ep["explicit"] = True
        # the whole row must pass the release-gate scan. A guid that reads as an address ("123@host")
        # is an id the app never shows, so it becomes a stable hash; anything else that still hits
        # (an audio URL with "name@host" in it) drops the episode.
        if release_pii_hits(ep["g"]):
            ep["g"] = "h:" + hashlib.sha1(ep["g"].encode("utf-8")).hexdigest()[:20]
        if release_pii_hits(to_bytes(ep).decode("utf-8")):
            if report is not None:
                report.append(ep["u"])
            continue
        eps.append((ms, order, ep))
    # newest first; undated rows keep feed order after the dated ones
    eps.sort(key=lambda x: (-x[0] if x[0] else 1, x[1]))
    return [e for _, _, e in eps[:max_eps]]

# ---------------------------------------------------------------- fetching


def fetch(url: str) -> bytes:
    import requests  # local import: the self-test and unit tests need no network stack

    last = None
    for attempt in range(ATTEMPTS):
        try:
            with requests.get(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.5"},
                              timeout=TIMEOUT_S, stream=True, allow_redirects=True) as r:
                if r.status_code != 200:
                    raise IOError("HTTP %d" % r.status_code)
                buf = bytearray()
                for chunk in r.iter_content(65536):
                    buf += chunk
                    if len(buf) >= FEED_CAP:
                        break
                return bytes(buf[:FEED_CAP])
        except Exception as e:  # noqa: BLE001 - any failure is retried once, then reported
            last = e
            if attempt + 1 < ATTEMPTS:
                time.sleep(2)
    raise IOError(str(last)[:200])

# ---------------------------------------------------------------- roster

REGION_TLD = re.compile(r"^https?://[^/]*\.(tw|hk|mo)(:\d+)?(/|$)", re.I)
REGION_WORD = re.compile(r"\b(taiwan|hong\s*kong|macau|macao|tibet)\b", re.I)


def validate_roster(doc: dict) -> list[str]:
    """Schema and region-guard check shared by sync_rosters.py and the builder."""
    errs = []
    if doc.get("schema") != 1:
        errs.append("schema must be 1")
    if not isinstance(doc.get("app"), str) or not ID_RE.match(doc.get("app") or ""):
        errs.append("bad app slug")
    if "allowScripts" in doc:
        al = doc["allowScripts"]
        if not isinstance(al, list) or not al or any(not isinstance(x, str) or x not in SCRIPT_RANGES for x in al):
            errs.append("allowScripts must be a non-empty list of %s" % ", ".join(sorted(SCRIPT_RANGES)))
    shows = doc.get("shows")
    if not isinstance(shows, list) or not shows:
        return errs + ["no shows"]
    ids = set()
    for s in shows:
        sid = s.get("id", "")
        if not ID_RE.match(sid or ""):
            errs.append("bad id %r" % sid)
        if sid in ids:
            errs.append("duplicate id %s" % sid)
        ids.add(sid)
        # the mandatory fields of a show; everything about cover art is optional because the builder
        # resolves and checks the cover on every run (README "Adding a show")
        for k in ("title", "publisher", "lang", "feedUrl", "topicNote", "verified", "addedBy"):
            if not isinstance(s.get(k), str) or not s.get(k):
                errs.append("%s: missing %s" % (sid, k))
        if "tier" not in s:
            errs.append("%s: missing tier" % sid)
        if not (s.get("feedUrl") or "").startswith("https://"):
            errs.append("%s: feedUrl not https" % sid)
        # artUrl, artUrlPublisher and appleId are optional hints for the cover-art resolver; when
        # present they must be valid. Only the resolved artUrl is emitted.
        for k in ("link", "artUrl", "artUrlPublisher"):
            v = s.get(k, "")
            if not isinstance(v, str) or (v and not v.startswith("https://")):
                errs.append("%s: %s must be https or empty" % (sid, k))
        if "appleId" in s and (type(s["appleId"]) is not int or s["appleId"] <= 0):
            errs.append("%s: appleId must be a positive integer" % sid)
        if "desc" in s and not isinstance(s["desc"], str):
            errs.append("%s: desc override must be a string" % sid)
        if "tier" in s and (type(s["tier"]) is not int or not 1 <= s["tier"] <= 4):
            errs.append("%s: tier must be 1 to 4" % sid)
        if "dormant" in s and s["dormant"] is not True:
            errs.append("%s: dormant must be true when present" % sid)
        # the builder reads the explicit flag from the feed on every run; a stored copy would go stale
        if "explicit" in s:
            errs.append("%s: explicit is derived from the feed, not stored in the roster" % sid)
        for k in ("title", "publisher"):
            if non_latin_letters(s.get(k) or ""):
                errs.append("%s: non-Latin letters in %s" % (sid, k))
            if any(c in (s.get(k) or "") for c in DASHES):
                errs.append("%s: em/en dash in %s" % (sid, k))
        for k in ("feedUrl", "link", "artUrl", "artUrlPublisher"):
            if REGION_TLD.search(str(s.get(k) or "")):
                errs.append("%s: contested TLD in %s" % (sid, k))
        for k in ("title", "publisher", "topicNote"):
            if REGION_WORD.search(s.get(k) or ""):
                errs.append("%s: contested region word in %s" % (sid, k))
    langs = doc.get("langs")
    if not isinstance(langs, dict) or not langs:
        errs.append("no langs")
    else:
        for lang, lst in langs.items():
            if len(set(lst)) != len(lst):
                errs.append("langs.%s has duplicates" % lang)
            for sid in lst:
                if sid not in ids:
                    errs.append("langs.%s: unknown id %s" % (lang, sid))
    return errs


def load_killswitch(app: str, path: str | None = None) -> dict:
    path = path or os.path.join(HERE, "killswitch.json")
    ks = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            ks = (json.load(fh) or {}).get(app) or {}
    mv = {"play": 0, "playAaos": 0, "appning": 0}
    mv.update({k: int(v) for k, v in (ks.get("minVersionCode") or {}).items()})
    return {"enabled": bool(ks.get("enabled", True)), "minVersionCode": mv,
            "disabledShows": sorted(set(ks.get("disabledShows") or []))}

# ---------------------------------------------------------------- snapshot + gate

SHOW_KEYS = ("id", "title", "publisher", "lang", "desc", "feedUrl", "link", "artUrl", "le", "episodes")
EP_KEYS = ("g", "t", "d", "u", "ms", "s")
OPTIONAL_KEYS = ("explicit",)  # present only when true


def _keys_ok(obj: dict, required) -> bool:
    return set(obj) - set(OPTIONAL_KEYS) == set(required) and set(obj) >= set(required)


def to_bytes(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def eps_cap(pos: int, top_eps: int, tail_eps: int, top: int) -> int:
    """The first `top` shows of a language file carry up to top_eps episodes, the rest tail_eps (file size bound)."""
    return top_eps if pos < top else tail_eps


def gate(snapshot: dict, roster: dict, lang: str, disabled=(), max_eps: int = DEFAULT_EPISODES,
         tail_eps: int = DEFAULT_TAIL_EPISODES, top: int = DEFAULT_TOP) -> list[str]:
    """Returns the reasons this language file must not ship; empty = pass."""
    errs = []
    allow = roster_allow(roster)  # extra scripts for episode t/d and show desc; title and publisher stay Latin
    try:
        body = to_bytes(snapshot)
        if json.loads(body.decode("utf-8")) != snapshot:
            errs.append("json round trip differs")
    except (TypeError, ValueError) as e:
        return ["json: %s" % e]
    if len(body) > MAX_FILE_BYTES:
        errs.append("file is %d bytes, over %d" % (len(body), MAX_FILE_BYTES))
    n_dash = sum(body.decode("utf-8").count(c) for c in DASHES)
    if n_dash:
        errs.append("%d em/en dash characters in the file" % n_dash)
    # the same scan the OEM release gate runs over a bundled seed (utf-8 and utf-16le); count only
    # in the message, because a hit may be a real address and gate logs are kept
    rel = release_pii_hits_bytes(body)
    if rel:
        errs.append("%d release-gate PII hits in the file" % len(rel))
    # an empty cover on one show is tolerated (never dropped for art); on more than 10 percent of
    # the file something systemic broke, so the previous file stays live
    shows_ = snapshot.get("shows") or []
    no_art = sum(1 for s in shows_ if isinstance(s, dict) and s.get("artUrl") == "")
    if shows_ and no_art > ART_MISSING_MAX * len(shows_):
        errs.append("%d of %d shows have no cover art (over %d percent)" % (no_art, len(shows_), int(ART_MISSING_MAX * 100)))
    if snapshot.get("schema") != 1 or snapshot.get("lang") != lang or snapshot.get("app") != roster.get("app"):
        errs.append("header mismatch")
    roster_ids = {s["id"] for s in roster["shows"]}
    wanted = [i for i in roster["langs"].get(lang, []) if i not in set(disabled)]
    shows = snapshot.get("shows") or []
    ids = [s.get("id") for s in shows]
    if len(set(ids)) != len(ids):
        errs.append("duplicate show ids")
    for sid in ids:
        if sid not in roster_ids:
            errs.append("show %s not in roster" % sid)
        if sid in set(disabled):
            errs.append("show %s is disabled" % sid)
    need = math.ceil(MIN_SHARE * len(wanted))
    present = len([i for i in ids if i in set(wanted)])
    if present < need or not shows:
        errs.append("only %d of %d roster shows (need %d)" % (present, len(wanted), need))
    for pos, s in enumerate(shows):
        sid = s.get("id")
        if not _keys_ok(s, SHOW_KEYS):
            errs.append("%s: keys %s" % (sid, sorted(s)))
            continue
        # the app reads the flag as a JSON boolean; "yes", 1 or false would be a schema drift
        if "explicit" in s and s["explicit"] is not True:
            errs.append("%s: explicit must be true when present" % sid)
        if not str(s["feedUrl"]).startswith("https://"):
            errs.append("%s: feedUrl not https" % sid)
        for k in ("link", "artUrl"):
            if s[k] and not str(s[k]).startswith("https://"):
                errs.append("%s: %s not https" % (sid, k))
        eps = s["episodes"]
        if not eps:
            errs.append("%s: no episodes" % sid)
        cap = eps_cap(pos, max_eps, tail_eps, top)
        if len(eps) > cap:
            errs.append("%s: %d episodes > %d at position %d" % (sid, len(eps), cap, pos + 1))
        if not isinstance(s["desc"], str) or len(s["desc"]) > SHOW_DESC_MAX:
            errs.append("%s: desc not a string of at most %d chars" % (sid, SHOW_DESC_MAX))
            continue
        for k in ("title", "publisher", "desc"):
            if non_latin_letters(s[k], allow if k == "desc" else ()):
                errs.append("%s: non-Latin %s" % (sid, k))
            if pii_hits(s[k]):
                errs.append("%s: PII in %s %r" % (sid, k, pii_hits(s[k])))
        last = None
        for e in eps:
            if not _keys_ok(e, EP_KEYS):
                errs.append("%s: episode keys %s" % (sid, sorted(e)))
                continue
            if "explicit" in e and e["explicit"] is not True:
                errs.append("%s: episode explicit must be true when present" % sid)
            if not str(e["u"]).startswith("https://"):
                errs.append("%s: audio not https %s" % (sid, e["u"]))
            if not isinstance(e["ms"], int) or not isinstance(e["s"], int) or e["s"] < 0:
                errs.append("%s: bad numbers" % sid)
            if len(e["t"]) < MIN_TITLE or len(e["d"]) > DESC_MAX:
                errs.append("%s: title/desc length" % sid)
            for k in ("t", "d"):
                if non_latin_letters(e[k], allow):
                    errs.append("%s: non-Latin letters in %s %r" % (sid, k, e[k][:40]))
                if pii_hits(e[k]):
                    errs.append("%s: PII in %s %r" % (sid, k, pii_hits(e[k])))
            if last is not None and e["ms"] and last and e["ms"] > last:
                errs.append("%s: episodes not newest first" % sid)
            last = e["ms"] or last
        if eps and s["le"] != max(e["ms"] for e in eps):
            errs.append("%s: le mismatch" % sid)
    return errs


def build_show(s: dict, eps: list[dict], feed_desc: str = "", explicit: bool = False, allow=()) -> dict:
    # a roster "desc" override wins over the feed's channel description
    desc = clean_show_desc(s["desc"], allow) if isinstance(s.get("desc"), str) else feed_desc
    out = {"id": s["id"], "title": clean_name(s["title"]), "publisher": clean_name(s["publisher"]), "lang": s["lang"], "desc": desc,
           "feedUrl": s["feedUrl"], "link": s.get("link") or "", "artUrl": s.get("artUrl") or "",
           "le": max((e["ms"] for e in eps), default=0), "episodes": eps}
    if explicit:
        out["explicit"] = True
    return out


def show_pii(show: dict) -> list[str]:
    """Release-gate hits in a show's own fields (episodes are checked row by row when parsed)."""
    return release_pii_hits(to_bytes({k: v for k, v in show.items() if k != "episodes"}).decode("utf-8"))


def collect(roster: dict, max_eps: int, now_ms: int, fetcher=fetch, prev_shows: dict | None = None,
            state: dict | None = None, disabled=(), log=print, feed_art: dict | None = None) -> tuple[dict, dict, set]:
    """Fetches every show once. Returns ({id: show json}, new state, ids of channel-explicit shows).

    max_eps is the largest per-show count any language file may carry; snapshot_for trims per position.
    feed_art, when given, receives {id: the feed's own cover URL} for the cover-art resolver."""
    prev_shows = prev_shows or {}
    state = state if state is not None else {"schema": 1, "shows": {}}
    st = state.setdefault("shows", {})
    todo = [s for s in roster["shows"] if s["id"] not in set(disabled)]
    allow = roster_allow(roster)

    def one(s):
        try:
            data = fetcher(s["feedUrl"])
            feed = parse_feed(data)
            return s, feed, None
        except Exception as e:  # noqa: BLE001 - reported per show
            return s, None, str(e)[:160]

    with ThreadPoolExecutor(PARALLEL) as ex:
        results = list(ex.map(one, todo))
    out, explicit = {}, set()
    for s, feed, err in results:
        sid = s["id"]
        rec = st.setdefault(sid, {})
        if feed is not None:
            # owner ruling Dec 10: a channel-explicit show stays in and is marked, not dropped
            is_explicit = _truthy_explicit(feed.get("explicit"))
            if is_explicit:
                explicit.add(sid)
            if feed_art is not None:
                feed_art[sid] = https_url(feed.get("image"))
            dropped = []
            eps = episodes_from_feed(feed, max_eps, now_ms, dropped, allow=allow)
            if dropped:
                log("  PII  %s: %d episode(s) dropped, the release-gate scan still hit the row" % (sid, len(dropped)))
            rec.update({"failedSince": None, "lastOk": now_ms})
            if eps:
                show = build_show(s, eps, clean_show_desc(feed.get("desc"), allow), is_explicit, allow)
                if show["desc"] and release_pii_hits(show["desc"]):
                    # a channel description is optional text: blank it rather than lose the show
                    log("  PII  %s: show description blanked, the release-gate scan hit it" % sid)
                    show["desc"] = ""
                if show_pii(show):
                    # count only: the hit itself may be a real address and CI logs are kept
                    log("  DROP %s: release-gate PII scan hits the show fields (%d)" % (sid, len(show_pii(show))))
                    continue
                out[sid] = show
                log("  ok   %-28s %2d eps (%s)%s" % (sid, len(eps), feed.get("parser"), " E" if is_explicit else ""))
            else:
                log("  DROP %s: no playable episodes" % sid)
            continue
        since = rec.get("failedSince") or now_ms
        rec["failedSince"] = since
        if sid in prev_shows and now_ms - since <= CARRY_DAYS * DAY_MS:
            ps = dict(prev_shows[sid])
            # files published before a hygiene rule existed must not fail today's gate
            ps["episodes"] = [dict(e, t=tidy(e["t"]), d=tidy(e["d"])) for e in ps["episodes"]]
            # titles published before the handle rule keep the name, lose the "@"; rows that would
            # still fail the release-gate scan are not carried
            ps["episodes"] = [e for e in (dict(e, t=clean_title(e["t"], allow)) if "@" in e["t"] else e for e in ps["episodes"])
                              if len(e["t"]) >= MIN_TITLE and not release_pii_hits(to_bytes(e).decode("utf-8"))]
            ps["desc"] = tidy(ps.get("desc") or "")
            if release_pii_hits(ps["desc"]):
                ps["desc"] = ""
            # roster fields win so a rename or art change still lands during an outage
            # carried shows keep their previous desc (older snapshots had none)
            ps.update({k: v for k, v in build_show(s, ps["episodes"], ps.get("desc") or "", allow=allow).items() if k != "episodes"})
            if not ps["episodes"] or show_pii(ps):
                log("  FAIL %s: %s (carry-over refused by the release-gate PII scan)" % (sid, err))
                continue
            out[sid] = ps
            log("  CARRY %s: %s (failing since %s)" % (sid, err, dt.datetime.fromtimestamp(since / 1000, dt.timezone.utc).date()))
        else:
            log("  FAIL %s: %s" % (sid, err))
    return out, state, explicit


def snapshot_for(roster: dict, lang: str, shows: dict, now_ms: int, top_eps: int = DEFAULT_EPISODES,
                 tail_eps: int = DEFAULT_TAIL_EPISODES, top: int = DEFAULT_TOP) -> dict:
    """Shows in roster order; the cap follows the position in this file, so one show may carry
    20 episodes in English (rank 5) and 10 in Spanish (rank 35, after the Spanish shows)."""
    picked = []
    for i in roster["langs"][lang]:
        if i in shows:
            s = shows[i]
            cap = eps_cap(len(picked), top_eps, tail_eps, top)
            if len(s["episodes"]) > cap:
                eps = s["episodes"][:cap]  # newest first, so le stays the newest
                s = dict(s, episodes=eps, le=max((e["ms"] for e in eps), default=0))
            picked.append(s)
    return {"schema": 1, "app": roster["app"], "lang": lang, "at": now_ms, "shows": picked}

# ---------------------------------------------------------------- cover art
#
# Owner requirement Dec 10: covers are always filled and stay filled when shows are added or a
# publisher changes its artwork, with nobody editing art URLs by hand. So every run resolves each
# show's cover from live sources and uses a URL only after a cheap GET proved it serves an image.
# Order: Apple (lookup by appleId, or found once by feed URL), the feed's own cover, the roster's
# artUrl then artUrlPublisher, then the cover the show had in the previous published file.

APPLE_LOOKUP = "https://itunes.apple.com/lookup?id=%s&entity=podcast"
APPLE_SEARCH = "https://itunes.apple.com/search?"
APPLE_BATCH = 100            # ids per lookup call (Apple's documented ceiling is higher; 100 keeps URLs short)
APPLE_GAP_S = 1.5            # between Apple calls: the public API allows about 20 per minute
APPLE_MAX_SEARCHES = 30      # per run; a bigger batch of hand-added shows finishes on the next runs
APPLE_SEARCH_RETRY_MS = 7 * DAY_MS
ART_TTL_MS = 7 * DAY_MS
ART_JITTER_MS = DAY_MS       # spreads the weekly re-checks over a day of runs instead of one run
ART_BAD_RETRY_MS = DAY_MS    # a failed candidate is tried again after a day, not on every run
ART_MISSING_MAX = 0.10
ART_SOURCES = ("apple", "feed", "roster", "carry")
ART_IMAGE_TYPES = ("application/octet-stream", "binary/octet-stream")  # besides image/*
ART_MAX_CHECK_BYTES = 512 * 1024
# sha256 of Apple's generic podcast placeholder as mzstatic serves it (200, 600 and 100 px variants,
# fetched Dec 10 2026 from .../Features/v4/5f/88/96/.../mza_1382744875394257421.png/<size>bb.jpg)
ART_PLACEHOLDER_SHA256 = frozenset((
    "ef9c8e09534cf7f7c2d2a53a15aed1a24bb69f9402f7b1ac882bb7fa64c377c5",
    "7de81e74736df13165b06660a68fc5f6b297b1653b52a97d969f20d000235f7e",
    "fb346dc903a3a597b1cd5b77e3edafd9ff4a024b31d5a16625e9ad903a198c97",
))


class AppleUnavailable(Exception):
    pass


def _apple_get_json(url: str):
    import requests

    last = None
    for attempt in range(ATTEMPTS):
        try:
            r = requests.get(url, headers={"User-Agent": UA, "Accept": "application/json"}, timeout=TIMEOUT_S)
        except Exception as e:  # noqa: BLE001 - retried once, then Apple is skipped for the run
            last = e
        else:
            if r.status_code in (403, 429):
                # throttled or blocked: a retry only deepens the block
                raise AppleUnavailable("HTTP %d" % r.status_code)
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError as e:
                    last = e
            else:
                last = IOError("HTTP %d" % r.status_code)
        if attempt + 1 < ATTEMPTS:
            time.sleep(2)
    raise AppleUnavailable(str(last)[:160])


def is_mz(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host == "mzstatic.com" or host.endswith(".mzstatic.com")


def mz_variant(url: str, px: int) -> str:
    """mzstatic serves any size by the last path segment (".../600x600bb.jpg")."""
    return url.rsplit("/", 1)[0] + "/%dx%dbb.jpg" % (px, px)


def apple_art_url(raw: str | None) -> str:
    u = https_url(raw)
    return mz_variant(u, 600) if u and is_mz(u) else u


def canon_feed(url: str | None) -> str:
    """Feed identity for matching: host lower-case, scheme, query and trailing slash ignored."""
    p = urllib.parse.urlsplit((url or "").strip())
    host = (p.hostname or "").lower()
    return host + p.path.rstrip("/") if host else ""


class AppleClient:
    """Apple iTunes Search API with spacing and a run-wide off switch: after a 403, 429 or repeated
    failure no further Apple call is made this run and every show falls back to its other sources."""

    def __init__(self, get_json=None, sleep=time.sleep, clock=time.monotonic, log=print):
        self.get_json = get_json or _apple_get_json
        self.sleep, self.clock, self.log = sleep, clock, log
        self.down = False
        self.calls = {"lookup": 0, "search": 0}
        self._last = None

    def _get(self, kind: str, url: str):
        if self.down:
            return None
        if self._last is not None:
            wait = APPLE_GAP_S - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
        self.calls[kind] += 1
        try:
            data = self.get_json(url)
        except Exception as e:  # noqa: BLE001 - any failure switches Apple off for this run
            data = None
            self.log("  apple %s: %s; Apple skipped for the rest of this run" % (kind, str(e)[:120]))
        finally:
            self._last = self.clock()
        if not isinstance(data, dict):
            self.down = True
            return None
        return data

    def lookup(self, ids) -> tuple[dict, set]:
        """({appleId: 600 px artwork URL}, ids Apple answered for). An answered id without a
        result is no longer listed; an unanswered id keeps its last known artwork."""
        found, answered = {}, set()
        ids = sorted(set(ids))
        for i in range(0, len(ids), APPLE_BATCH):
            chunk = ids[i:i + APPLE_BATCH]
            data = self._get("lookup", APPLE_LOOKUP % ",".join(str(x) for x in chunk))
            if data is None:
                break
            answered.update(chunk)
            want = set(chunk)
            for r in data.get("results") or []:
                cid = r.get("collectionId") or r.get("trackId")
                art = apple_art_url(r.get("artworkUrl600"))
                if cid in want and art:
                    found[cid] = art
        return found, answered

    def search(self, title: str, feed_url: str):
        """The appleId whose feedUrl is this feed, 0 when Apple has none, None when Apple did not answer.
        Only the US storefront is asked (never tw, hk or mo)."""
        q = urllib.parse.urlencode({"media": "podcast", "entity": "podcast", "term": title,
                                    "country": "US", "limit": 25})
        data = self._get("search", APPLE_SEARCH + q)
        if data is None:
            return None
        want = canon_feed(feed_url)
        for r in data.get("results") or []:
            cid = r.get("collectionId")
            if type(cid) is int and cid > 0 and want and canon_feed(r.get("feedUrl")) == want:
                return cid
        return 0


def verify_image(url: str) -> bool:
    """True when a GET answers with image bytes. mzstatic: the small 200 px variant (cheap and the
    size the app asks for first); elsewhere the first 2 KB only."""
    import requests

    target = mz_variant(url, 200) if is_mz(url) else url
    headers = {"User-Agent": UA, "Accept": "image/*"}
    if not is_mz(url):
        headers["Range"] = "bytes=0-2047"
    for attempt in range(ATTEMPTS):
        try:
            with requests.get(target, headers=headers, timeout=TIMEOUT_S, stream=True, allow_redirects=True) as r:
                # 206 is the normal answer to a Range request
                if r.status_code in (200, 206):
                    ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if not (ct.startswith("image/") or ct in ART_IMAGE_TYPES):
                        return False
                    if not is_mz(url):
                        return bool(next(r.iter_content(2048), b""))
                    # mzstatic: the whole 200 px variant (a few KB), so Apple's generic placeholder is
                    # recognised by its bytes even under a path the URL rule does not know
                    body = b""
                    for chunk in r.iter_content(65536):
                        body += chunk
                        if len(body) > ART_MAX_CHECK_BYTES:
                            break
                    return bool(body) and not is_placeholder_bytes(body)
                if r.status_code < 500 and r.status_code != 429:
                    return False  # 4xx is an answer, not a hiccup
        except Exception:  # noqa: BLE001 - retried once, then the candidate falls through
            pass
        if attempt + 1 < ATTEMPTS:
            time.sleep(1)
    return False


def art_ttl(url: str) -> int:
    jitter = int(hashlib.sha1(url.encode("utf-8")).hexdigest()[:8], 16) % ART_JITTER_MS
    return ART_TTL_MS - jitter


def is_placeholder_art(url: str) -> bool:
    """Apple's generic grey podcast tile (Dec 10: hype-id ngobrol-sinema showed it in the car). Show
    artwork lives under a Podcasts*, PodcastSource* (or, for old shows, Music*) thumb family; the
    placeholder is served from the Features family, which never holds a show's own cover."""
    if not is_mz(url or ""):
        return False
    path = urllib.parse.urlsplit(url).path
    m = re.match(r"/image/thumb/([^/]+)/", path)
    return bool(m) and m.group(1).lower().startswith("features")


def is_placeholder_bytes(body: bytes) -> bool:
    return hashlib.sha256(body).hexdigest() in ART_PLACEHOLDER_SHA256


def _art_ok_url(u: str) -> str:
    u = https_url(u)
    if not u or REGION_TLD.search(u) or release_pii_hits(u) or is_placeholder_art(u):
        return ""
    return u


def resolve_art(roster: dict, shows: dict, feed_art: dict, prev_shows: dict, state: dict, now_ms: int,
                apple: AppleClient, verifier=None, log=print) -> dict:
    """Picks a verified cover for every show in `shows`. Returns {"art": {id: url or ""},
    "source": {id: source}, "fresh": ids verified by a request this run, "checks": request count}.
    Updates state["art"]; a missing or malformed record only means more checks."""
    verifier = verifier or verify_image
    st = state.get("art")
    if not isinstance(st, dict):
        st = {}
    by_id = {s["id"]: s for s in roster["shows"]}
    # records of shows that left the roster go; malformed records start over
    st = {k: v for k, v in st.items() if k in by_id and isinstance(v, dict)}
    state["art"] = st
    ids = [i for i in by_id if i in shows]
    recs = {i: st.setdefault(i, {}) for i in ids}

    def valid_id(v):
        return type(v) is int and v > 0

    # 1b. a show without appleId: find it once by feed URL, remember the hit or the miss for a week
    n_search = 0
    for i in ids:
        s, rec = by_id[i], recs[i]
        if valid_id(s.get("appleId")):
            rec["appleId"] = s["appleId"]
            continue
        if valid_id(rec.get("appleId")):
            continue
        searched = rec.get("appleSearchedAt")
        if isinstance(searched, int) and now_ms - searched < APPLE_SEARCH_RETRY_MS:
            continue
        if n_search >= APPLE_MAX_SEARCHES or apple.down:
            continue
        n_search += 1
        hit = apple.search(s["title"], s["feedUrl"])
        if hit is None:
            continue
        rec["appleId"] = hit or None
        rec["appleSearchedAt"] = now_ms
        if hit:
            log("  apple: %s matched by feed URL (id %d)" % (i, hit))

    # 1a. one batched lookup picks up artwork changes
    aids = {i: recs[i]["appleId"] for i in ids if valid_id(recs[i].get("appleId"))}
    found, answered = apple.lookup(aids.values()) if aids else ({}, set())

    def candidates(i):
        s, rec, aid = by_id[i], recs[i], aids.get(i)
        out = []
        if aid in found:
            rec["appleUrl"] = found[aid]
            out.append((found[aid], "apple"))
        elif aid and aid not in answered:
            # Apple did not answer this run: keep its last known artwork rather than switch covers
            last = rec.get("appleUrl") if isinstance(rec.get("appleUrl"), str) else ""
            if not last and is_mz(s.get("artUrl") or ""):
                last = s["artUrl"]
            out.append((last, "apple"))
        out.append((feed_art.get(i) or "", "feed"))
        out.append((s.get("artUrl") or "", "roster"))
        out.append((s.get("artUrlPublisher") or "", "roster"))
        out.append(((prev_shows.get(i) or {}).get("artUrl") or "", "carry"))
        seen, uniq = set(), []
        for u, src in out:
            u = _art_ok_url(u) if isinstance(u, str) else ""
            if u and u not in seen:
                seen.add(u)
                uniq.append((u, src))
        return uniq

    cand = {i: candidates(i) for i in ids}

    def walk(i):
        rec = recs[i]
        bad = rec.get("bad") if isinstance(rec.get("bad"), dict) else {}
        keep_bad, checks = {}, 0
        chosen = ("", "", False)
        for url, src in cand[i]:
            at = rec.get("verifiedAt")
            if rec.get("url") == url and isinstance(at, int) and now_ms - at < art_ttl(url):
                chosen = (url, src, False)  # verified within the week: no request
                break
            b = bad.get(url)
            if isinstance(b, int) and now_ms - b < ART_BAD_RETRY_MS:
                keep_bad[url] = b
                continue
            checks += 1
            try:
                ok = bool(verifier(url))
            except Exception:  # noqa: BLE001 - a crashing check is a failed check
                ok = False
            if ok:
                rec["url"], rec["verifiedAt"] = url, now_ms
                chosen = (url, src, True)
                break
            keep_bad[url] = now_ms
            if rec.get("url") == url:
                rec["url"], rec["verifiedAt"] = "", 0
        if keep_bad:
            rec["bad"] = keep_bad
        else:
            rec.pop("bad", None)
        if chosen[0]:
            rec["source"] = chosen[1]
        rec.setdefault("appleId", None)
        rec.setdefault("appleSearchedAt", None)
        return chosen, checks

    with ThreadPoolExecutor(PARALLEL) as ex:  # at most PARALLEL checks in flight
        results = dict(zip(ids, ex.map(walk, ids)))
    art = {i: r[0][0] for i, r in results.items()}
    for i in ids:
        if not art[i]:
            log("ART MISSING %s" % i)
    return {"art": art, "source": {i: r[0][1] for i, r in results.items() if r[0][0]},
            "fresh": {i for i, r in results.items() if r[0][2]},
            "checks": sum(r[1] for r in results.values())}


def art_summary(lang: str, snap: dict, res: dict) -> str:
    ids = [s["id"] for s in snap["shows"]]
    by_src = {k: sum(1 for i in ids if res["source"].get(i) == k and res["art"].get(i)) for k in ART_SOURCES}
    with_art = sum(1 for i in ids if res["art"].get(i))
    return "art %s: %d shows, %d with art (apple %d, feed %d, roster %d, carry %d), %d missing, %d verified this run" % (
        lang, len(ids), with_art, by_src["apple"], by_src["feed"], by_src["roster"], by_src["carry"],
        len(ids) - with_art, sum(1 for i in ids if i in res["fresh"]))

# ---------------------------------------------------------------- storage


class LocalStore:
    def __init__(self, root: str):
        self.root = root

    def get(self, name: str) -> bytes | None:
        p = os.path.join(self.root, name)
        if not os.path.exists(p):
            return None
        with open(p, "rb") as fh:
            return fh.read()

    def put(self, name: str, body: bytes, immutable: bool) -> None:
        os.makedirs(self.root, exist_ok=True)
        tmp = os.path.join(self.root, name + ".tmp")
        with open(tmp, "wb") as fh:
            fh.write(body)
        os.replace(tmp, os.path.join(self.root, name))

    def list(self) -> list[str]:
        return sorted(os.listdir(self.root)) if os.path.isdir(self.root) else []

    def delete(self, name: str) -> None:
        os.remove(os.path.join(self.root, name))


class R2Store:
    """Bodies are stored gzip-encoded; get() returns the decompressed bytes."""

    def __init__(self, app: str):
        import boto3

        self.s3 = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT_URL"],
                               aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                               aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"], region_name="auto")
        self.bucket = os.environ.get("R2_BUCKET", "halcyon-news-tts")
        self.prefix = "cast/%s/" % app

    def get(self, name: str) -> bytes | None:
        from botocore.exceptions import ClientError

        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=self.prefix + name)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
        body = obj["Body"].read()
        # boto3 does not undo Content-Encoding, so decompress here
        if obj.get("ContentEncoding") == "gzip" or body[:2] == b"\x1f\x8b":
            body = gzip.decompress(body)
        return body

    def put(self, name: str, body: bytes, immutable: bool) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=self.prefix + name, Body=gzip.compress(body, mtime=0),
                           ContentEncoding="gzip", ContentType="application/json",
                           CacheControl="public, max-age=31536000, immutable" if immutable else "public, max-age=300")

    def list(self) -> list[str]:
        names, token = [], None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": self.prefix}
            if token:
                kw["ContinuationToken"] = token
            r = self.s3.list_objects_v2(**kw)
            names += [o["Key"][len(self.prefix):] for o in r.get("Contents", [])]
            if not r.get("IsTruncated"):
                return names
            token = r.get("NextContinuationToken")

    def delete(self, name: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=self.prefix + name)


def _json_or_none(b: bytes | None):
    if not b:
        return None
    try:
        return json.loads(b.decode("utf-8"))
    except ValueError:
        return None


def load_prev(store) -> tuple[dict | None, dict, dict]:
    """Previous manifest, {lang: snapshot}, {show id: show json (first language that has it)}."""
    man = _json_or_none(store.get("manifest.json"))
    snaps, shows = {}, {}
    if man:
        for lang, f in (man.get("files") or {}).items():
            body = store.get(f["path"])
            if body and hashlib.sha256(body).hexdigest() == f.get("sha256"):
                snap = _json_or_none(body)
                if snap:
                    snaps[lang] = snap
                    for s in snap.get("shows", []):
                        # the same show may sit in the 20-episode tier in one language and the 10 in another:
                        # carry the fuller copy
                        if len(s.get("episodes") or []) > len((shows.get(s["id"]) or {}).get("episodes") or []):
                            shows[s["id"]] = s
    return man, snaps, shows


def _same_content(a: dict | None, b: dict) -> bool:
    if not a:
        return False
    return {k: v for k, v in a.items() if k != "at"} == {k: v for k, v in b.items() if k != "at"}

# ---------------------------------------------------------------- main run


def run(roster_path: str, out_dir: str | None, publish: bool, seed_dir: str | None, max_eps: int,
        prev_dir: str | None = None, fetcher=fetch, now_ms: int | None = None, store=None, log=print,
        tail_eps: int = DEFAULT_TAIL_EPISODES, top: int = DEFAULT_TOP, apple_get=None, verifier=None,
        sleep=time.sleep) -> int:
    with open(roster_path, encoding="utf-8") as fh:
        roster = json.load(fh)
    errs = validate_roster(roster)
    if errs:
        log("roster invalid: " + "; ".join(errs))
        return 2
    app = roster["app"]
    now_ms = now_ms or int(time.time() * 1000)
    ks = load_killswitch(app)
    if store is None:
        store = R2Store(app) if publish else LocalStore(out_dir or os.path.join("out", "cast", app))
    prev_store = LocalStore(prev_dir) if prev_dir else (store if publish else None)
    prev_man, prev_snaps, prev_shows = load_prev(prev_store) if prev_store else (None, {}, {})
    state = (_json_or_none(prev_store.get("state.json")) if prev_store else None)
    if not isinstance(state, dict):  # missing or corrupt: start over (art is then re-verified, slower)
        state = {"schema": 1, "shows": {}, "retired": {}}
    for k in ("shows", "retired", "art"):
        if not isinstance(state.get(k), dict):
            state[k] = {}

    log("[%s] %d shows, langs %s" % (app, len(roster["shows"]), ",".join(roster["langs"])))
    feed_art = {}
    shows, state, explicit = collect(roster, max(max_eps, tail_eps), now_ms, fetcher, prev_shows, state, ks["disabledShows"],
                                     log, feed_art=feed_art)
    apple = AppleClient(apple_get, sleep=sleep, log=log)
    art_res = resolve_art(roster, shows, feed_art, prev_shows, state, now_ms, apple, verifier, log)
    for sid in shows:
        shows[sid] = dict(shows[sid], artUrl=art_res["art"].get(sid, ""))
    log("art requests: apple lookup %d, apple search %d, image checks %d"
        % (apple.calls["lookup"], apple.calls["search"], art_res["checks"]))
    art_missing = sorted(sid for sid in shows if not art_res["art"].get(sid))

    files, failed, seeds = {}, [], {}
    for lang in roster["langs"]:
        snap = snapshot_for(roster, lang, shows, now_ms, max_eps, tail_eps, top)
        log(art_summary(lang, snap, art_res))
        reasons = gate(snap, roster, lang, ks["disabledShows"], max_eps, tail_eps, top)
        if reasons:
            failed.append(lang)
            log("GATE FAIL %s: %s" % (lang, "; ".join(reasons[:8])))
            if prev_man and lang in (prev_man.get("files") or {}):
                files[lang] = prev_man["files"][lang]  # previous file stays live
            continue
        if _same_content(prev_snaps.get(lang), snap) and prev_man:
            files[lang] = prev_man["files"][lang]  # unchanged: no new file, no app download
            seeds[lang] = to_bytes(prev_snaps[lang])
            log("%s: unchanged, keeps %s" % (lang, files[lang]["path"]))
            continue
        body = to_bytes(snap)
        sha = hashlib.sha256(body).hexdigest()
        name = "%s.%s.json" % (lang, sha[:12])
        store.put(name, body, immutable=True)
        back = store.get(name)
        if back is None or hashlib.sha256(back).hexdigest() != sha:
            failed.append(lang)
            log("READBACK FAIL %s" % name)
            if prev_man and lang in (prev_man.get("files") or {}):
                files[lang] = prev_man["files"][lang]
            continue
        files[lang] = {"path": name, "sha256": sha, "bytes": len(body), "shows": len(snap["shows"]),
                       "episodes": sum(len(s["episodes"]) for s in snap["shows"])}
        seeds[lang] = body
        n_ex = sum(1 for s in snap["shows"] if s.get("explicit"))
        n_ex_eps = sum(1 for s in snap["shows"] for e in s["episodes"] if e.get("explicit"))
        log("%s: %s %d bytes, %d shows, %d episodes, %d explicit shows, %d explicit episodes"
            % (lang, name, len(body), files[lang]["shows"], files[lang]["episodes"], n_ex, n_ex_eps))

    if files:
        manifest = {"schema": 1, "app": app, "at": now_ms, "enabled": ks["enabled"],
                    "minVersionCode": ks["minVersionCode"], "disabledShows": ks["disabledShows"], "files": files}
        store.put("manifest.json", to_bytes(manifest), immutable=False)  # manifest last
        retire(store, state, {f["path"] for f in files.values()}, now_ms, log)
        store.put("state.json", to_bytes(state), immutable=False)
    if seed_dir:
        os.makedirs(seed_dir, exist_ok=True)
        for lang, body in seeds.items():
            with open(os.path.join(seed_dir, "%s.json" % lang), "wb") as fh:
                fh.write(body)
            log("seed %s.json %d bytes" % (lang, len(body)))
    if explicit:
        log("channel-explicit (kept, marked): %s" % ", ".join(sorted(explicit)))
    # run summary: a show without a verified cover is never silent
    if art_missing:
        log("ART MISSING total: %d of %d shows without a verified cover: %s"
            % (len(art_missing), len(shows), ", ".join(art_missing)))
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # an annotation on the run page, outside the collapsed per-roster log group
            log("::warning title=cast art %s::%d show(s) without a verified cover: %s"
                % (app, len(art_missing), ", ".join(art_missing)))
    else:
        log("art: all %d shows have a verified cover" % len(shows))
    if failed:
        log("FAILED languages: %s" % ", ".join(failed))
        return 1
    return 0


def retire(store, state: dict, live: set, now_ms: int, log=print) -> None:
    """Deletes data files that left the manifest more than RETIRE_DAYS ago (apps may still hold the old manifest)."""
    retired = state.setdefault("retired", {})
    for name in store.list():
        if not DATA_RE.match(name) or name in live:
            retired.pop(name, None)
            continue
        since = retired.setdefault(name, now_ms)
        if now_ms - since > RETIRE_DAYS * DAY_MS:
            store.delete(name)
            retired.pop(name, None)
            log("deleted retired %s" % name)
    for name in list(retired):
        if name in live:
            retired.pop(name)

# ---------------------------------------------------------------- self-test

_GOOD_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel>
<title>Fixture</title><itunes:explicit>false</itunes:explicit>
<description><![CDATA[<p>A weekly show about K-pop comebacks and fandom news. Mail us at hello@example.com</p>]]></description>
<item><title>Episode two</title><description><![CDATA[<p>Talk about BTS. Mail us at a.b@example.com</p>]]></description>
<guid>g2</guid><pubDate>Tue, 08 Dec 2026 10:00:00 +0000</pubDate><itunes:duration>1:02:03</itunes:duration>
<enclosure url="http://cdn.example.com/2.mp3" type="audio/mpeg"/></item>
<item><title>Episode one</title><description>First</description><guid>g1</guid>
<pubDate>Mon, 07 Dec 2026 10:00:00 GMT</pubDate><itunes:duration>45:00</itunes:duration>
<enclosure url="https://cdn.example.com/1.mp3" type="audio/mpeg"/></item>
</channel></rss>"""


def _fixture_roster() -> dict:
    return {"schema": 1, "app": "selftest", "topic": "kpop", "langs": {"en": ["a", "b"]},
            "shows": [{"id": i, "title": "Show " + i.upper(), "publisher": "Pub", "lang": "en",
                       "feedUrl": "https://example.com/%s.xml" % i, "link": "", "artUrl": "https://example.com/%s.jpg" % i,
                       "tier": 1, "topicNote": "x", "verified": "2026-12-09", "addedBy": "harvest"} for i in ("a", "b")]}


def _selftest_art_and_handles(roster: dict, now: int, results: list) -> None:
    """Cover art resolution with injected network, and the release-gate PII rules."""
    import copy

    def rep(name, ok, detail):
        results.append(ok)
        print("%s %-34s %s" % ("PASS" if ok else "FAIL", name, detail))

    mz_old = "https://is1-ssl.mzstatic.com/image/thumb/P/v4/o/old.jpg/600x600bb.jpg"
    mz_new = "https://is1-ssl.mzstatic.com/image/thumb/P/v4/n/new.jpg/100x100bb.jpg"
    r = copy.deepcopy(roster)
    r["shows"][0].update(appleId=11, artUrl=mz_old)
    del r["shows"][1]["artUrl"]  # b: no appleId, no art: the feed cover must fill it
    shows = {"a": {}, "b": {}}
    feed_art = {"a": "https://cdn.example.com/a-feed.jpg", "b": "https://cdn.example.com/b-feed.jpg"}
    checked = []

    def apple_ok(url):
        if "lookup" in url:
            return {"results": [{"collectionId": 11, "artworkUrl600": mz_new}]}
        return {"results": []}
    state = {}
    res = resolve_art(r, shows, feed_art, {}, state, now, AppleClient(apple_ok, sleep=lambda s: None, log=lambda *_: None),
                      lambda u: checked.append(u) or True, log=lambda *_: None)
    want_a = mz_new.rsplit("/", 1)[0] + "/600x600bb.jpg"
    rep("art: Apple change + feed fill", res["art"] == {"a": want_a, "b": feed_art["b"]}
        and res["source"] == {"a": "apple", "b": "feed"}, res["art"])
    checked.clear()
    res2 = resolve_art(r, shows, feed_art, {}, state, now + DAY_MS,
                       AppleClient(lambda u: (_ for _ in ()).throw(AppleUnavailable("HTTP 429")), sleep=lambda s: None,
                                   log=lambda *_: None), lambda u: checked.append(u) or True, log=lambda *_: None)
    rep("art: Apple down keeps art, cached", res2["art"] == res["art"] and not checked, "%d checks" % len(checked))
    res3 = resolve_art(r, shows, {}, {}, {}, now, AppleClient(apple_ok, sleep=lambda s: None, log=lambda *_: None),
                       lambda u: False, log=lambda *_: None)
    snap = snapshot_for(r, "en", {k: dict(v, artUrl=res3["art"][k]) for k, v in
                                  collect(r, 20, now, fetcher=lambda u: _GOOD_FEED, log=lambda *_: None)[0].items()}, now)
    errs = gate(snap, r, "en")
    ph = "https://is1-ssl.mzstatic.com/image/thumb/Features/v4/5f/88/96/x/mza_1.png/600x600bb.jpg"
    res4 = resolve_art(r, shows, feed_art, {}, {}, now,
                       AppleClient(lambda u: {"results": [{"collectionId": 11, "artworkUrl600": ph}]} if "lookup" in u
                                   else {"results": []}, sleep=lambda s: None, log=lambda *_: None),
                       lambda u: True, log=lambda *_: None)
    rep("art: Apple placeholder skipped", res4["art"]["a"] == feed_art["a"] and not is_placeholder_art(mz_old)
        and is_placeholder_art(ph), res4["art"]["a"])
    rep("art: none verifies, kept + gated", [s["artUrl"] for s in snap["shows"]] == ["", ""]
        and any("cover art" in e for e in errs), errs[:1])
    for name, raw, want in (("handle: ft. @artist in title", "Live (ft. @some_artist)", "Live (ft. some_artist)"),
                            ("handle: glued ft.@artist", "Live (ft.@some_artist)", "Live (ft. some_artist)"),
                            ("handle: @handle at title start", "@kpopfan talks comebacks", "kpopfan talks comebacks"),
                            ("handle: then punctuation", "Thanks @guest_one! Part 2", "Thanks guest_one! Part 2"),
                            ("email in title removed", "Mail fan.mail@example.com now", "Mail now"),
                            ("title without @ unchanged", "BTS live in Seoul, part 2", "BTS live in Seoul, part 2")):
        got = clean_title(raw)
        rep(name, got == want and not release_pii_hits(got), repr(got))
    bad = copy.deepcopy(snap)
    for s in bad["shows"]:
        s["artUrl"] = "https://example.com/x.jpg"
    rep("gate: art control passes", not gate(bad, r, "en"), gate(bad, r, "en")[:1])
    bad["shows"][0]["episodes"][0]["t"] = "Guest ft.@someone"
    rep("gate: release-gate PII in a title", any("release-gate" in e for e in gate(bad, r, "en")), gate(bad, r, "en")[:1])


def selftest() -> int:
    """Each gate must reject a known-bad fixture and accept the good one (positive control)."""
    import copy
    now = parse_date_ms("Wed, 09 Dec 2026 00:00:00 GMT")
    roster = _fixture_roster()
    shows, _, explicit = collect(roster, 20, now, fetcher=lambda u: _GOOD_FEED, log=lambda *_: None)
    good = snapshot_for(roster, "en", shows, now)
    results = []

    def check(name, snap, want_pass, **kw):
        errs = gate(snap, roster, "en", **kw)
        ok = (not errs) == want_pass
        results.append(ok)
        print("%s %-34s %s" % ("PASS" if ok else "FAIL", name, "accepted" if not errs else "rejected: " + errs[0][:70]))

    check("good fixture", good, True)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"][0]["u"] = "http://x.example/a.mp3"
    check("cleartext audio url", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["feedUrl"] = "http://example.com/a.xml"
    check("cleartext feed url", bad, False)
    ok_ex = copy.deepcopy(good); ok_ex["shows"][0]["explicit"] = True; ok_ex["shows"][0]["episodes"][0]["explicit"] = True
    check("explicit flags true (kept)", ok_ex, True)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"][0]["explicit"] = "yes"
    check("episode explicit not JSON true", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["explicit"] = False
    check("show explicit false (must be omitted)", bad, False)
    bad = copy.deepcopy(good); bad["shows"][1]["id"] = "a"
    check("duplicate ids", bad, False)
    bad = copy.deepcopy(good); bad["shows"][1]["id"] = "zz"
    check("id not in roster", bad, False)
    bad = copy.deepcopy(good); bad["shows"] = bad["shows"][:1]
    check("under 60 percent of roster", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"] = []
    check("show with no episodes", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"][0]["d"] = "write to fan@example.com"
    check("PII email in description", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"][0]["d"] = "call +1 555 123 4567"
    check("PII phone in description", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"][0]["d"] = "follow @someone"
    check("PII handle in description", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"][0]["t"] = "Episode 방탄"
    check("non-Latin episode title", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["title"] = "防弾 Show"
    check("non-Latin show title", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["desc"] = "x" * 301
    check("show desc over 300 chars", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["desc"] = "Write to fan@example.com any time"
    check("PII in show desc", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["desc"] = "Weekly talk \ubc29\ud0c4 show"
    check("non-Latin show desc", bad, False)
    bad = copy.deepcopy(good); del bad["shows"][0]["desc"]
    check("show desc missing", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"][0]["s"] = float("nan")
    check("non-JSON value", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"][0]["d"] = "Talk \u2014 more talk"
    check("em dash in a text field", bad, False)
    bad = copy.deepcopy(good); bad["shows"][0]["episodes"] = bad["shows"][0]["episodes"] * 11
    check("over the episode cap", bad, False, max_eps=20)
    bad = copy.deepcopy(good); bad["shows"][1]["episodes"] = bad["shows"][1]["episodes"][:1] * 2
    check("tail show over its cap", bad, False, max_eps=20, tail_eps=1, top=1)
    check("tail cap control", good, True, max_eps=20, tail_eps=2, top=1)
    bad = copy.deepcopy(good); bad["shows"][0]["desc"] = ""; bad["pad"] = "x" * MAX_FILE_BYTES
    check("file over 1.5 MB", bad, False)
    folded = clean_desc("BTS \u2014 live 2019\u20132021: \u2015 encore \u2013")
    ok = folded == "BTS, live 2019-2021: encore"
    results.append(ok)
    print("%s %-34s %r" % ("PASS" if ok else "FAIL", "builder dash fold", folded))
    # the builder output itself must carry the scrubbed and upgraded values
    ep = good["shows"][0]["episodes"][0]
    ok = ep["u"].startswith("https://") and "@" not in ep["d"] and ep["s"] == 3723
    results.append(ok)
    print("%s %-34s %s" % ("PASS" if ok else "FAIL", "builder scrub/upgrade/duration", ep))
    desc = good["shows"][0]["desc"]
    ok = desc == "A weekly show about K-pop comebacks and fandom news."
    results.append(ok)
    print("%s %-34s %r" % ("PASS" if ok else "FAIL", "builder show desc (dangling cut)", desc))
    # explicit channel and item are kept and marked; a clean feed carries no key at all
    ex_feed = _GOOD_FEED.replace(b"<itunes:explicit>false</itunes:explicit>", b"<itunes:explicit>yes</itunes:explicit>", 1)         .replace(b"<guid>g1</guid>", b"<guid>g1</guid><itunes:explicit>true</itunes:explicit>")
    ex, _, ex_ids = collect(roster, 20, now, fetcher=lambda u: ex_feed, log=lambda *_: None)
    a = ex["a"]
    ok = ex_ids == {"a", "b"} and a.get("explicit") is True and [e.get("explicit") for e in a["episodes"]] == [None, True]         and "explicit" not in good["shows"][0] and not gate(snapshot_for(roster, "en", ex, now), roster, "en")
    results.append(ok)
    print("%s %-34s %s" % ("PASS" if ok else "FAIL", "builder keeps + marks explicit", [e.get("explicit") for e in a["episodes"]]))
    # optional Apple cover fields: accepted when valid, refused otherwise; the snapshot carries artUrl only
    apple_art = "https://is1-ssl.mzstatic.com/image/thumb/Podcasts1/v4/a/b/c/x.jpg/600x600bb.jpg"
    ar = copy.deepcopy(roster)
    ar["shows"][0].update(appleId=1458858435, artUrlPublisher="https://example.com/orig.jpg", artUrl=apple_art)
    base_errs = set(validate_roster(roster))  # the fixture's one-letter ids are not roster slugs; count only new errors
    for name, k, v, want_ok in (("roster appleId + artUrlPublisher ok", None, None, True),
                                ("roster appleId zero", "appleId", 0, False),
                                ("roster appleId as string", "appleId", "1458858435", False),
                                ("roster artUrlPublisher http", "artUrlPublisher", "http://example.com/a.jpg", False)):
        r2 = copy.deepcopy(ar)
        if k:
            r2["shows"][0][k] = v
        errs = [e for e in validate_roster(r2) if e not in base_errs]
        ok = (not errs) == want_ok
        results.append(ok)
        print("%s %-34s %s" % ("PASS" if ok else "FAIL", name, "accepted" if not errs else "rejected: " + errs[0][:70]))
    ash, _, _ = collect(ar, 20, now, fetcher=lambda u: _GOOD_FEED, log=lambda *_: None)
    a0 = snapshot_for(ar, "en", ash, now)["shows"][0]
    ok = a0["artUrl"] == apple_art and "appleId" not in a0 and "artUrlPublisher" not in a0
    results.append(ok)
    print("%s %-34s %s" % ("PASS" if ok else "FAIL", "snapshot emits artUrl only", sorted(k for k in a0 if k.startswith("a"))))
    # allowScripts: Devanagari kept in episode t/d and show desc only when the roster lists it
    hi = "बॉलीवुड ख़बरें १२।"
    dv_feed = _GOOD_FEED.replace(b"<title>Episode two</title>", ("<title>Episode two %s</title>" % hi).encode("utf-8"))         .replace(b"A weekly show", ("%s A weekly show" % hi).encode("utf-8"))
    dr = copy.deepcopy(roster); dr["allowScripts"] = ["Devanagari"]
    dsh, _, _ = collect(dr, 20, now, fetcher=lambda u: dv_feed, log=lambda *_: None)
    dsnap = snapshot_for(dr, "en", dsh, now)
    ok = hi in dsnap["shows"][0]["episodes"][0]["t"] and hi in dsnap["shows"][0]["desc"] and not gate(dsnap, dr, "en")
    results.append(ok)
    print("%s %-34s %r" % ("PASS" if ok else "FAIL", "allowScripts keeps Devanagari", dsnap["shows"][0]["episodes"][0]["t"]))
    lsh, _, _ = collect(roster, 20, now, fetcher=lambda u: dv_feed, log=lambda *_: None)
    # (letters and digits go; the danda is punctuation the Latin rule has always let through)
    ok = lsh["a"]["episodes"][0]["t"].startswith("Episode two") and not non_latin_letters(lsh["a"]["episodes"][0]["t"]) \
        and "१" not in lsh["a"]["episodes"][0]["t"] and not non_latin_letters(lsh["a"]["desc"])
    results.append(ok)
    print("%s %-34s %r" % ("PASS" if ok else "FAIL", "no allowScripts strips Devanagari", lsh["a"]["episodes"][0]["t"]))
    check("Devanagari t without allowScripts", dsnap, False)
    bad = copy.deepcopy(dsnap); bad["shows"][0]["title"] = "Show " + hi
    errs = gate(bad, dr, "en"); ok = bool(errs); results.append(ok)
    print("%s %-34s %s" % ("PASS" if ok else "FAIL", "Devanagari show title refused", errs[:1]))
    for name, k, v in (("roster Devanagari title refused", "title", "Show " + hi),
                       ("roster Devanagari publisher refused", "publisher", hi)):
        r2 = copy.deepcopy(dr); r2["shows"][0][k] = v
        errs = [e for e in validate_roster(r2) if e not in base_errs]
        ok = bool(errs); results.append(ok)
        print("%s %-34s %s" % ("PASS" if ok else "FAIL", name, errs[:1]))
    for name, v, want_ok in (("roster allowScripts Devanagari ok", ["Devanagari"], True),
                             ("roster allowScripts unknown script", ["Hangul"], False),
                             ("roster allowScripts not a list", "Devanagari", False)):
        r2 = copy.deepcopy(roster); r2["allowScripts"] = v
        errs = [e for e in validate_roster(r2) if e not in base_errs]
        ok = (not errs) == want_ok; results.append(ok)
        print("%s %-34s %s" % ("PASS" if ok else "FAIL", name, "accepted" if not errs else "rejected: " + errs[0][:70]))
    _selftest_art_and_handles(roster, now, results)
    print("selftest: %d/%d" % (sum(results), len(results)))
    return 0 if all(results) else 1


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--roster", help="roster JSON (cast/rosters/<slug>.cast.json)")
    ap.add_argument("--out", help="output directory when not publishing")
    ap.add_argument("--publish", action="store_true", help="upload to R2 (cast/<app>/)")
    ap.add_argument("--prev", help="directory with a previous run's files (carry-over without R2)")
    ap.add_argument("--seed-dir", help="also write <lang>.json for the app's assets")
    ap.add_argument("--episodes", type=int, default=DEFAULT_EPISODES, help="episodes per show in the first --top shows")
    ap.add_argument("--episodes-tail", type=int, default=DEFAULT_TAIL_EPISODES, help="episodes per show after the first --top")
    ap.add_argument("--top", type=int, default=DEFAULT_TOP, help="shows per language file that get --episodes")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.roster:
        ap.error("--roster is required")
    prev = a.prev
    if not a.publish and prev is None and a.out:
        prev = a.out  # a local re-run carries over from its own last output
    return run(a.roster, a.out, a.publish, a.seed_dir, a.episodes, prev_dir=prev, tail_eps=a.episodes_tail, top=a.top)


if __name__ == "__main__":
    sys.exit(main())
