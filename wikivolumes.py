#!/usr/bin/env python3
"""wikivolumes.py — volume->last-chapter maps from English Wikipedia.

Why this exists. manga-track.py translates "volume 5 read" into a chapter
number for AniList, and gets the volume boundaries from MangaDex. MangaDex
strips official chapters for many licensed series, so for those it reports one
stub volume or none at all, and they could never push progress. Wikipedia
keeps a volume list for most of them.

Nothing here reads prose. Wikipedia's Naruto article says in its text that
Part I ends at chapter 238 while its own tables say 244, so every number comes
from a {{Graphic novel list}} block. Five list formats turn up across these
articles and all are handled:

    #<li value="8">              a "#" list that states where it starts
    {{Numbered list|start=8      a template list, sometimes split across
                                 ChapterList and ChapterListCol2
    * 3. "Title"                 a bullet with the chapter number
    *Chapter 3: "Title"          the same spelled out; unnumbered side
                                 stories in such a list must not be counted
    *Chapters: 1-5               a range in place of a title list

A map is returned only when it passes every check in validate(): volumes
contiguous, chapter numbering contiguous across volume boundaries, nearly all
of the shelf covered, plausible chapters per volume, and a last chapter that
does not exceed what AniList says the series holds. Anything else comes
back as a reason string for the caller to report, because a wrong map would
overstate progress and AniList progress is never lowered again.

Standalone:
    wikivolumes.py "Some Series" --volumes 20   resolve one series and print
"""
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://en.wikipedia.org/w/api.php"
UA = "manga-shelf/1.0 (+https://github.com/franz-rosenzweig/manga-shelf)"
PAUSE = 1.0          # Wikipedia throttles bursts; one call a second is safe
MAX_CHAPTERS_PER_VOLUME = 40
BACKOFF = (5, 15, 30, 60, 60)
STOP = {"the", "of", "a", "an", "and", "list", "chapters", "chapter", "manga",
        "volumes", "volume", "vol", "digital", "complete", "collection",
        "edition", "perfect", "part"}


def _api(**params):
    params.setdefault("format", "json")
    params.setdefault("formatversion", "2")
    url = API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503) and attempt < 4:
                time.sleep(BACKOFF[attempt])
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < 4:
                time.sleep(BACKOFF[attempt])
                continue
            raise
    return {}


def wikitext(page):
    d = _api(action="parse", page=page, prop="wikitext", redirects=1)
    if "error" in d or "parse" not in d:
        return None
    return d["parse"]["wikitext"]


# ---------------------------------------------------------------- parsing

def _numbered_spans(section):
    """every {{Numbered list}} in a chapter list, as (start chapter, items)"""
    out, pos = [], 0
    while True:
        i = section.find("{{Numbered list", pos)
        if i < 0:
            return out
        depth, j = 0, i
        while j < len(section):
            if section.startswith("{{", j):
                depth += 1
                j += 2
                continue
            if section.startswith("}}", j):
                depth -= 1
                j += 2
                if depth == 0:
                    break
                continue
            j += 1
        block, pos = section[i:j], j
        m = re.search(r"\|\s*start\s*=\s*(\d+)", block)
        start = int(m.group(1)) if m else 1
        items = [ln for ln in block.splitlines()
                 if ln.lstrip().startswith("|")
                 and not re.match(r"\s*\|\s*start\s*=", ln)]
        if items:
            out.append((start, len(items)))


def _extract(section):
    """-> (explicit last chapter, or None) and ((start, count), or None)"""
    spans = _numbered_spans(section)
    if spans:
        return max(s + n - 1 for s, n in spans), None
    nums = [float(m.group(1)) for m in
            re.finditer(r"^\s*[*#]+\s*(?:Chapter\s*)?(\d+(?:\.\d+)?)\s*[.:]",
                        section, re.M)]
    if nums:
        return max(nums), None
    # a compact range instead of a title list, e.g. "*Chapters: 1-5"
    spans = re.findall(
        r"^\s*[*#][^\n]*?(\d+(?:\.\d+)?)\s*[\u2010-\u2015-]\s*(\d+(?:\.\d+)?)",
        section, re.M)
    if spans:
        return max(float(b) for _, b in spans), None
    items = [ln for ln in section.splitlines()
             if ln.lstrip().startswith("#") and not ln.lstrip().startswith("#*")]
    if items:
        m = re.search(r'<li\s+value\s*=\s*"?(\d+)"?', section)
        return None, ((int(m.group(1)) if m else None), len(items))
    return None, None


def parse_blocks(text):
    """-> {volume: (explicit last chapter or None, hash list or None)}"""
    out = {}
    for b in text.split("{{Graphic novel list")[1:]:
        if b.lstrip().startswith("/header"):
            continue
        mv = re.search(r"\|\s*VolumeNumber\s*=\s*(\d+)", b)
        # the list may be ChapterList, or split across ChapterListCol1/Col2/Col3
        params = list(re.finditer(r"^\s*\|\s*([A-Za-z0-9]+)\s*=", b, re.M))
        start = next((m for m in params if m.group(1).startswith("ChapterList")), None)
        if not (mv and start):
            continue
        rest = b[start.end():]
        stop = next((m for m in re.finditer(r"^\s*\|\s*([A-Za-z0-9]+)\s*=", rest, re.M)
                     if not m.group(1).startswith("ChapterList")), None)
        section = rest[:stop.start()] if stop else rest
        last, hashed = _extract(section)
        if last is not None or hashed is not None:
            # an article may carry a second table for another edition; the
            # first list for a volume number wins
            out.setdefault(int(mv.group(1)), (last, hashed))
    return out


def chain(raw):
    """-> {volume: (first chapter, last chapter)}; hash lists may omit a start"""
    vols, prev_end = {}, None
    for vol in sorted(raw):
        last, hashed = raw[vol]
        if last is not None:
            first = None if prev_end is None else prev_end + 1
        else:
            start, count = hashed
            if start is None:
                # a "#" list states its number only when it does not simply
                # continue; the first volume of a series starts at chapter 1
                start = (prev_end + 1 if prev_end is not None
                         else (1 if vol == 1 else None))
            if start is None:
                continue
            first = start
            last = first + count - 1
        vols[vol] = (first, last)
        prev_end = last
    return vols


# ------------------------------------------------------------- validation

def validate(vols, shelf_volumes, anilist_total):
    """-> (map, reason). map is None when anything at all looks off."""
    if len(vols) < 2:
        return None, "fewer than two volumes in the article"
    ks = sorted(vols)
    gaps = [v for v in range(ks[0], ks[-1] + 1) if v not in vols]
    if gaps:
        return None, f"article is missing volume(s) {gaps[:5]}"
    if ks[0] != 1:
        return None, f"article starts at volume {ks[0]}"
    for i in range(1, len(ks)):
        if vols[ks[i]][1] <= vols[ks[i - 1]][1]:
            return None, f"chapter numbers stop increasing at volume {ks[i]}"
        first = vols[ks[i]][0]
        if first is not None and first != vols[ks[i - 1]][1] + 1:
            return None, (f"volume {ks[i]} starts at chapter {first:g}, but "
                          f"volume {ks[i-1]} ended at {vols[ks[i-1]][1]:g}")
    counts = [vols[ks[i]][1] - (vols[ks[i - 1]][1] if i else 0)
              for i in range(len(ks))]
    if min(counts) < 1:
        return None, "a volume would hold no chapters"
    if max(counts) > MAX_CHAPTERS_PER_VOLUME:
        return None, f"a volume would hold {max(counts):g} chapters"
    # near-complete coverage is enough: manga-track reports any volume it has
    # no mapping for and understates progress, which is safe because progress
    # is never lowered. A big shortfall still means the wrong article.
    if shelf_volumes and ks[-1] < shelf_volumes * 0.9:
        return None, (f"article covers {ks[-1]} volume(s), the shelf goes to "
                      f"v{shelf_volumes}")
    last = vols[ks[-1]][1]
    if anilist_total and last > anilist_total * 1.05:
        return None, (f"last chapter {last:g} overshoots AniList's total of "
                      f"{anilist_total}")
    return {str(v): vols[v][1] for v in ks}, ""


# ------------------------------------------------------------- searching

def _tokens(s):
    s = re.sub(r"\([^)]*\)", " ", s or "")
    return {w for w in re.findall(r"[a-z0-9]+", s.lower())
            if w not in STOP and len(w) > 1}


def _core(article_title):
    t = re.sub(r"^List of\s+", "", article_title, flags=re.I)
    t = re.sub(r"\s+chapters(\s*\(.*\))?$", "", t, flags=re.I)
    return t


def title_matches(article_title, names):
    """one name's meaningful words must contain the article's, or vice versa"""
    a = _tokens(_core(article_title))
    if not a:
        return False
    for n in names:
        t = _tokens(n)
        if t and (a <= t or t <= a):
            return True
    return False


def candidates(names):
    """chapter-list articles worth parsing, best first

    intitle: is what finds a series split across several articles, as Naruto
    is across Part I and two Part II pages.
    """
    seen, out = set(), []
    for name in [n for n in names if n]:
        for query in (f'intitle:"List of {name} chapters"',
                      f'intitle:"{name}" intitle:chapters',
                      f'"List of {name} chapters"'):
            try:
                d = _api(action="query", list="search", srsearch=query, srlimit=10)
            except Exception:
                continue
            for hit in d.get("query", {}).get("search", []):
                t = hit["title"]
                if t in seen:
                    continue
                seen.add(t)
                if t.lower().startswith("list of") and title_matches(t, names):
                    out.append(t)
            time.sleep(PAUSE)
            if out:
                break
        if out:
            break
    # a shorter series keeps its volume list on the main article instead of a
    # chapter-list one; `seen` is not consulted here because a search hit that
    # was filtered out above is exactly the page we may now want
    if not out:
        for name in [n for n in names if n]:
            out.extend(p for p in (name, f"{name} (manga)") if p not in out)
            break
    return out


def resolve(names, shelf_volumes=0, anilist_total=0):
    """-> (volume map, source article(s), reason)

    names: the folder's parsed title, then any aliases (MangaDex's canonical
    title is a good second guess when the folder is a release-group name).
    """
    pages = candidates(names)
    if not pages:
        return None, "", "no Wikipedia article found"
    merged, used, why = {}, [], ""
    for page in pages[:8]:
        text = wikitext(page)
        time.sleep(PAUSE)
        if not text:
            continue
        blocks = parse_blocks(text)
        if not blocks:
            continue
        if not title_matches(page, names):
            continue
        merged.update(blocks)
        used.append(page)
        got, why = validate(chain(merged), shelf_volumes, anilist_total)
        if got:
            return got, ", ".join(used), ""
    if not used:
        return None, "", "no volume list in the article(s) found"
    return None, ", ".join(used), why or "volume list did not validate"


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("title")
    ap.add_argument("--alias", action="append", default=[])
    ap.add_argument("--volumes", type=int, default=0, help="volumes on the shelf")
    ap.add_argument("--total", type=int, default=0, help="AniList total chapters")
    a = ap.parse_args()
    m, src, reason = resolve([a.title] + a.alias, a.volumes, a.total)
    if m:
        ks = sorted(m, key=int)
        print(f"{a.title}: {len(ks)} volumes from {src}, last chapter {m[ks[-1]]:g}")
        print(json.dumps(m, indent=2, sort_keys=True))
    else:
        print(f"{a.title}: no usable map ({reason})" + (f" [{src}]" if src else ""))
        sys.exit(1)
