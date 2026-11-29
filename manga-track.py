#!/usr/bin/env python3
"""manga-track.py — set AniList reading progress for a volume-based manga library.

The problem this solves. AniList counts CHAPTERS. A manga library laid out the
way manga-import.py lays it out (MANGA_LIBRARY, one folder per series) is
mostly one file per VOLUME, and "volume 5 read" is not "chapter 5": volume 5 of
a weekly series can easily end at chapter 45. This script translates volumes
to chapters using MangaDex's volume->chapter data, and Wikipedia's volume lists
where MangaDex has none (wikivolumes.py, tried once per series and cached in
track-map.json; --refresh retries, --no-wiki skips it).

Reads: the library folder (series and files), Komga's read state (KOMGA_URL
       and KOMGA_API_KEYS; Komga's own reader, OPDS clients and anything that
       syncs through Komga all keep it there), and AniList's list for your
       account (the token in ANILIST_TOKEN_FILE).
Writes: nothing to AniList unless --push is given. With --push it adds a series
        to your AniList list when it isn't there, and sets its progress. Every
        run keeps track-map.json up to date with what it looked up, and when
        STATUS_FILE is set, a --push run leaves a one-line summary there.

Progress comes from filenames with the importer's own parser, never from a
chapter number some other app parsed, which is how a release year can reach
AniList as a chapter (a 2019 release "at chapter 2019"). AniList progress that
looks like a year is reported as corrupt.

Safety. Progress is never lowered; if AniList is already ahead of what the
library says, the series is reported and left alone (--allow-lower overrides).
A series whose volume mapping is missing or looks wrong is reported, never
guessed at. --push is required for every write to AniList, so a plain run is
always safe. An entry's status on AniList is left as it is (only a series added
here gets one: Reading when it has progress, Plan to read when it has none).

track-map.json holds one entry per library folder and is meant to be edited:

  "Moonlit Harbor - Deluxe Edition": {
    "anilistId": 100000,
    "volumes": {"1": 8, "2": 16, "3": 24},   <- volume -> its LAST chapter
    "note": "deluxe edition, 2 original volumes per book"
  }

Set "skip": true to exclude a series, "searchTitle" to give Wikipedia another
name to look for, and "trustVolumes": true to use a volumes block the checks
would refuse. Anything you write by hand is kept; the script only fills in
fields that are missing.

Settings come from the environment first and settings.env beside this script
second (see settings.example.env).

Usage:
  manga-track.py                 report what would change, write nothing to AniList
  manga-track.py --push          add and update on AniList
  manga-track.py --only Harbor   restrict to matching series
  manga-track.py --refresh       re-resolve MangaDex data for unmapped series
"""
import argparse
import fcntl
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILE_EXT = {".cbz", ".cbr", ".cb7", ".zip", ".rar", ".pdf", ".epub"}
ANILIST = "https://graphql.anilist.co"
MANGADEX = "https://api.mangadex.org"
# an omnibus or perfect edition puts several original volumes in one book, so
# Wikipedia's volume list does not describe this shelf and must not be used;
# these need a "volumes" block written by hand
SPECIAL_EDITION = re.compile(
    r"perfect edition|kanzenban|bunkoban|omnibus|deluxe|complete edition"
    r"|box ?set|\d+-in-\d+", re.I)
# what --status N means
STATUS = {1: "CURRENT", 2: "COMPLETED", 3: "PAUSED", 4: "DROPPED", 5: "PLANNING"}
UA = "manga-shelf/1.0 (+https://github.com/franz-rosenzweig/manga-shelf)"
MDEX_PAUSE = 0.35          # MangaDex asks for <5 req/s
WRITE_PAUSE = 1.5          # AniList allows ~30 requests a minute while degraded

sys.path.insert(0, str(HERE))
import importlib.util

_spec = importlib.util.spec_from_file_location("manga_import", HERE / "manga-import.py")
mi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mi)

import wikivolumes


def log(msg):
    print(f"{time.strftime('%F %T')} manga-track: {msg}", flush=True)


class RateLimited(Exception):
    """AniList refused because we are going too fast."""


class NotConnected(Exception):
    pass


class AniList:
    """AniList's GraphQL API, signed in with the token in ANILIST_TOKEN_FILE.

    The file holds either the bare token or JSON with "access_token" and, if
    you like, "expires_at" (Unix time), so a run can say the token ran out
    instead of failing at AniList.
    """

    def __init__(self, token_file):
        try:
            raw = token_file.read_text(encoding="utf-8").strip()
        except (FileNotFoundError, PermissionError, IsADirectoryError):
            raw = ""
        try:
            t = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            t = {"access_token": raw}        # a bare token pasted into the file
        if isinstance(t, str):
            t = {"access_token": t}
        if not isinstance(t, dict) or not t.get("access_token"):
            raise NotConnected(f"AniList isn't connected: no token in {token_file} "
                               f"(see ANILIST_TOKEN_FILE in the README)")
        if t.get("expires_at") and t["expires_at"] < time.time():
            raise NotConnected(f"the AniList token in {token_file} ran out: get a new one")
        self.token = t["access_token"]
        self.viewer = self("{ Viewer { id name } }")["Viewer"]

    def __call__(self, query, **variables):
        body = json.dumps({"query": query, "variables": variables}).encode()
        req = urllib.request.Request(ANILIST, data=body, headers={
            "Content-Type": "application/json", "Accept": "application/json",
            "Authorization": "Bearer " + self.token, "User-Agent": UA})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    payload = json.load(r)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < 3:
                    wait = int(exc.headers.get("Retry-After") or 60)
                    log(f"AniList rate limit, waiting {wait}s…")
                    time.sleep(wait + 1)
                    continue
                if exc.code in (400, 401):
                    text = exc.read().decode(errors="replace")[:300]
                    if "Invalid token" in text or exc.code == 401:
                        raise NotConnected("AniList turned the token away: get a new one")
                    raise SystemExit("AniList error: " + text)
                raise
        else:
            raise RateLimited("AniList kept saying too many requests")
        if payload.get("errors"):
            raise SystemExit("AniList error: " + json.dumps(payload["errors"])[:400])
        return payload["data"]


LIST_QUERY = """
query ($u: Int) {
  MediaListCollection(userId: $u, type: MANGA) {
    lists { entries { mediaId progress status media { chapters } } }
  }
}
"""

SAVE = """
mutation ($m: Int, $p: Int, $s: MediaListStatus) {
  SaveMediaListEntry(mediaId: $m, progress: $p, status: $s) { mediaId progress status }
}
"""


def library(root):
    """{series folder: [file names]}, the way the importer lays it out."""
    out = {}
    for d in sorted(root.iterdir() if root.is_dir() else []):
        if not d.is_dir() or d.name.startswith("."):
            continue
        files = sorted(f.name for f in d.iterdir() if f.is_file() and f.suffix.lower() in FILE_EXT)
        if files:
            out[d.name] = files
    return out


def write_status(summary=None, error=None):
    """A one-line record of the last run, for a dashboard or another app to
    show. Only written when STATUS_FILE is set."""
    path = mi.setting_path("STATUS_FILE")
    if path is None:
        return
    data = {"at": int(time.time()), "summary": summary, "error": error}
    try:
        save_json(path, data)
    except OSError:
        pass


def mdex(path, **params):
    url = f"{MANGADEX}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(2)
                continue
            raise
    return {}


def num(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def resolve_mangadex(title):
    """-> (mangadex id, anilist id, canonical title, {volume: last chapter}) or None"""
    data = mdex("/manga", title=title, limit=5, **{"order[relevance]": "desc"})
    for entry in data.get("data", []):
        attrs = entry.get("attributes", {})
        anilist = num((attrs.get("links") or {}).get("al"))
        if anilist is None:
            continue
        names = attrs.get("title", {})
        canonical = names.get("en") or next(iter(names.values()), title)
        time.sleep(MDEX_PAUSE)
        try:
            agg = mdex(f"/manga/{entry['id']}/aggregate",
                       **{"translatedLanguage[]": "en"}).get("volumes", {})
        except Exception:
            agg = {}
        # English uploads are stripped for many licensed series; the unfiltered
        # aggregate sometimes still carries the volume structure
        if len([v for v in agg if v != "none"]) < 2:
            time.sleep(MDEX_PAUSE)
            try:
                other = mdex(f"/manga/{entry['id']}/aggregate").get("volumes", {})
            except Exception:
                other = {}
            if len([v for v in other if v != "none"]) > len([v for v in agg if v != "none"]):
                agg = other
        volumes = {}
        for vol, block in (agg or {}).items():
            v = num(vol)
            if v is None:
                continue
            chapters = [c for c in (num(k) for k in block.get("chapters", {})) if c is not None]
            if chapters:
                volumes[str(int(v))] = max(chapters)
        return entry["id"], int(anilist), canonical, volumes
    return None


def sanitize_volumes(volumes):
    """Drop volume entries whose chapter number cannot be right.

    Volume N cannot end before chapter N, since each volume holds at least one
    chapter. MangaDex numbers the first volumes of some series 0.03 to 0.14,
    on a prototype's scale rather than the series', and mapping through those
    would report volume 4 as chapter 0.14. Dropping the entry leaves the volume
    unmapped, which is reported, instead of silently wrong.
    """
    clean, dropped = {}, []
    for key, chapter in (volumes or {}).items():
        try:
            v, c = int(key), float(chapter)
        except (TypeError, ValueError):
            continue
        if c < v:
            dropped.append(key)
        else:
            clean[str(v)] = c
    return clean, sorted(dropped, key=int)


def end_volume(parsed):
    """the volume a file finishes; an omnibus v01-03 finishes volume 3"""
    v = parsed.vol_num
    if v is None:
        return None
    return float(v[1]) if isinstance(v, tuple) else float(v)


def compute(files, volumes):
    """files: [(Parsed, isRead)] -> dict of what the library says was read

    Chapter-named and volume-named files are kept apart, because they are
    trustworthy to very different degrees: a chapter file states its own
    number, a volume file only states a number we have to translate.
    """
    out = {"chapter": 0.0, "volume": 0.0, "missing": set(),
           "modes": set(), "vol_files": 0, "max_vol": 0.0}
    for parsed, is_read in files:
        vol = end_volume(parsed)
        if vol is not None:
            out["vol_files"] += 1
            out["max_vol"] = max(out["max_vol"], vol)
        if not is_read:
            continue
        if parsed.ch_num is not None:
            out["chapter"] = max(out["chapter"], float(parsed.ch_num))
            out["modes"].add("chapter")
            continue
        if vol is None:
            continue
        out["modes"].add("volume")
        key = str(int(vol))
        if key in volumes:
            out["volume"] = max(out["volume"], float(volumes[key]))
        else:
            out["missing"].add(key)
    out["missing"] = sorted(out["missing"], key=lambda k: int(k))
    return out


def volume_map_is_reliable(volumes, vol_files, max_vol):
    """Does MangaDex's volume list actually describe this release?

    Three ways it does not:

    - MangaDex strips official chapters for many licensed series and leaves a
      single stub volume. Mapping "volume 2 read" through that stub yields
      chapter 1, which would then stick on AniList forever, since progress is
      never lowered. Long-running licensed series often look like this.
    - Only a handful of scattered volumes are present (volumes 8 to 10 and
      nothing else, say), so most of the shelf has no mapping at all.
    - The chapter numbers are on a different scale entirely. Some series have
      their early chapters numbered 0.01, 0.02 and so on, so volume 4 "ends"
      at chapter 0.14. A volume cannot end before chapter N, so that is the
      check.
    """
    if not volumes:
        return False, "MangaDex lists no volumes"
    mapped = sorted(int(k) for k in volumes)
    if vol_files and len(mapped) < max(1, vol_files) * 0.6:
        return False, (f"MangaDex has {len(mapped)} volume(s), the library has "
                       f"{vol_files}")
    if vol_files and mapped[-1] < max(1, int(max_vol)) * 0.6:
        return False, (f"MangaDex stops at volume {mapped[-1]}, the library goes "
                       f"to v{int(max_vol)}")
    odd = [v for v in mapped if float(volumes[str(v)]) < v]
    if len(odd) > max(1, len(mapped) * 0.2):
        return False, (f"chapter numbers look like a different scale "
                       f"(volume {odd[0]} would end at chapter "
                       f"{float(volumes[str(odd[0])]):g})")
    previous, out_of_order = -1.0, 0
    for v in mapped:
        c = float(volumes[str(v)])
        out_of_order += c < previous
        previous = c
    if out_of_order:
        return False, f"volume-to-chapter numbers are not increasing ({out_of_order} step-backs)"
    return True, ""


def komga_read_paths():
    """{library-relative path: when it was finished} for what Komga says is
    finished, across every configured account (an ISO time, the latest any
    account has).

    Komga scopes read progress PER USER, so reading on an e-reader that syncs
    as its own limited account and reading in the web UI as the admin land in
    different places. Each key in KOMGA_API_KEYS is asked separately and the
    results unioned, so it does not matter which account you happen to be
    reading as. One account failing does not discard what the others
    returned. Missing or unreachable Komga contributes nothing.
    """
    url = os.environ.get("KOMGA_URL", "").strip()
    keys = [k.strip() for k in os.environ.get("KOMGA_API_KEYS", "").split(",") if k.strip()]
    if not (url and keys):
        return {}, "not configured"
    library_root = mi.setting_path("MANGA_LIBRARY")
    cfg = {"url": url,
           "root": os.environ.get("KOMGA_ROOT", "").strip() or str(library_root or "/data/manga")}

    all_paths, notes = {}, []
    for n, key in enumerate(keys, 1):
        paths, note = _komga_paths_for(cfg, key)
        for p, when in paths.items():
            all_paths[p] = max(all_paths.get(p, ""), when)
        if note:
            notes.append(f"key {n}: {note}")
    return all_paths, "; ".join(notes)


def _komga_paths_for(cfg, api_key):
    base = cfg["url"].rstrip("/")
    root = cfg.get("root", "/data/manga").rstrip("/") + "/"

    def get(path):
        req = urllib.request.Request(base + path,
                                     headers={"X-API-Key": api_key, "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    # Komga hands an ADMIN the full path in `url` but a plain user only the bare
    # filename, and a reading account is better off not being an admin. So the
    # series folder is recovered from seriesId instead of parsed out of the
    # path, which also rules out two series sharing a filename.
    try:
        series = {}
        page = 0
        while True:
            data = get(f"/api/v1/series?size=500&page={page}")
            for s in data.get("content", []):
                series[s["id"]] = s["name"]
            if data.get("last", True):
                break
            page += 1

        paths, page = {}, 0
        while True:
            data = get(f"/api/v1/books?read_status=READ&size=500&page={page}")
            for book in data.get("content", []):
                raw = (book.get("url") or "").strip()
                if not raw:
                    continue
                when = str((book.get("readProgress") or {}).get("readDate") or "")
                if raw.startswith(root):          # admin key: full path
                    paths[raw[len(root):]] = when
                else:                             # plain user: filename only
                    folder = series.get(book.get("seriesId"))
                    if folder:
                        paths[f"{folder}/{raw.split('/')[-1]}"] = when
            if data.get("last", True):
                break
            page += 1
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, KeyError) as exc:
        return {}, f"unreachable ({exc})"
    return paths, ""


def looks_like_a_year(value, names, folder, file_count):
    """Is this AniList progress actually a release year, not a chapter?

    A tracker that parses chapter numbers out of filenames on its own can put
    the release year on AniList instead ("Series (2019).cbz" at chapter 2019).
    The number landing in year range is the first signal. The second is that
    it dwarfs what the shelf could hold, at more than 20 chapters for every
    file present, which spares a genuinely long series whose files are
    chapters. The year cannot always be found in the filenames, since renaming
    tools often strip it; the folder name usually still carries it.
    """
    if value is None or value != int(value) or not (1900 <= value <= 2100):
        return False
    year = int(value)
    if f"({year})" in folder or f"({year}-" in folder or f"-{year})" in folder:
        return True
    if any(f"({year})" in n for n in names):
        return True
    return value > max(1, file_count) * 20


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)



def main():
    mi.load_settings()
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--push", action="store_true", help="actually add and update on AniList")
    ap.add_argument("--only", metavar="TEXT", help="only series whose folder contains TEXT")
    ap.add_argument("--refresh", action="store_true",
                    help="re-resolve MangaDex for series that have no volume map")
    ap.add_argument("--allow-lower", action="store_true",
                    help="permit lowering progress that is already higher on AniList")
    ap.add_argument("--pause", type=float, default=WRITE_PAUSE, metavar="SEC",
                    help="seconds between writes; AniList rate-limits bursts")
    ap.add_argument("--bind-all", action="store_true",
                    help="also add series with nothing read yet, so the whole "
                         "library appears on AniList")
    ap.add_argument("--status", type=int, metavar="N", default=None,
                    help="status for a series added with no progress: "
                         "1 reading, 2 completed, 3 on hold, 4 dropped, "
                         "5 plan to read (default 5)")
    ap.add_argument("--no-wiki", action="store_true",
                    help="do not fall back to Wikipedia for volume boundaries")
    ap.add_argument("--wiki-preview", action="store_true",
                    help="show the volume maps Wikipedia would supply and store "
                         "none of them")
    ap.add_argument("--no-notify", action="store_true", help="never run NOTIFY_CMD")
    ap.add_argument("--state-dir", type=Path, default=mi.default_state_dir(),
                    help="lock and default map location (default: MANGA_STATE_DIR "
                         "or ~/.local/state/manga-shelf)")
    ap.add_argument("--map", type=Path, default=None,
                    help="the editable map (default: STATE_DIR/track-map.json)")
    args = ap.parse_args()
    if args.map is None:
        args.map = args.state_dir / "track-map.json"
    root = mi.setting_path("MANGA_LIBRARY")
    if root is None:
        sys.exit("manga-track: set MANGA_LIBRARY; see settings.example.env")
    if not root.is_dir():
        log(f"library folder missing: {root}")
        return 1

    args.state_dir.mkdir(parents=True, exist_ok=True)
    lock = open(args.state_dir / ".track.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0

    token_file = mi.setting_path("ANILIST_TOKEN_FILE", args.state_dir / "anilist-token")
    try:
        api = AniList(token_file)
    except NotConnected as exc:
        log(str(exc))
        write_status(error=str(exc))
        return 1

    tmap = load_json(args.map, {})
    komga_read, komga_note = komga_read_paths()
    if komga_note:
        log(f"Komga: {komga_note}")
    elif komga_read:
        log(f"Komga: {len(komga_read)} file(s) finished there")

    entries = {}
    for lst in api(LIST_QUERY, u=api.viewer["id"])["MediaListCollection"]["lists"]:
        for e in lst["entries"]:
            entries[e["mediaId"]] = e

    rows, changes, problems, binds = [], [], [], []
    for folder, filenames in library(root).items():
        if args.only and args.only.lower() not in folder.lower():
            continue
        entry = tmap.setdefault(folder, {})
        if entry.get("skip"):
            continue

        files, names = [], []
        for name in filenames:
            names.append(name)
            path = f"{folder}/{name}"
            files.append((mi.parse(name), path in komga_read))
        read_count = sum(1 for _, r in files if r)

        # a series MangaDex cannot match is not retried every run; --refresh
        # forces another attempt after you have edited the folder name or map
        needs_lookup = (entry.get("anilistId") is None and not entry.get("lookupFailed"))
        if needs_lookup or (args.refresh and not entry.get("volumes")):
            title = mi.parse(folder).series or folder
            log(f"resolving {folder!r} on MangaDex…")
            try:
                found = resolve_mangadex(title)
            except Exception as exc:
                found = None
                log(f"  MangaDex lookup failed: {exc}")
            time.sleep(MDEX_PAUSE)
            if found:
                mdid, alid, canonical, volumes = found
                entry.setdefault("anilistId", alid)
                entry.setdefault("mangadexId", mdid)
                entry.setdefault("mangadexTitle", canonical)
                if volumes and not entry.get("volumes"):
                    entry["volumes"] = volumes
            else:
                entry.setdefault("anilistId", None)
                entry["lookupFailed"] = True
                entry.setdefault("note", "no MangaDex match carrying an AniList id — "
                                         "set anilistId and volumes by hand, then --refresh")

        alid = entry.get("anilistId")
        on_list = entries.get(alid) if alid else None

        # MangaDex has no volume data for many licensed series, so a
        # series it cannot map is offered to Wikipedia once and the answer is
        # cached; a folder added later is looked up on its next run only.
        # a MangaDex stub of one or two volumes is as useless as none at all,
        # so an unusable map from the last run is retried here too
        stale = (not entry.get("volumes")
                 or (entry.get("volumeMapUsable") is False
                     and not entry.get("trustVolumes")))
        if stale and not args.no_wiki and SPECIAL_EDITION.search(folder):
            entry["wikipediaChecked"] = True
            entry["wikipediaNote"] = ("special edition: volumes are renumbered, "
                                      "so a Wikipedia volume list cannot map it")
            log(f"{folder}: special edition — Wikipedia volume lists do not "
                f"apply; write a \"volumes\" block by hand")
        elif (stale and not args.no_wiki
                and (args.refresh or not entry.get("wikipediaChecked"))):
            shelf = max([int(v) for v in (end_volume(p) for p, _ in files)
                         if v is not None] or [0])
            total = int((on_list or {}).get("media", {}).get("chapters") or 0) if on_list else 0
            wnames = [mi.parse(folder).series or folder,
                      entry.get("mangadexTitle"), entry.get("searchTitle")]
            log(f"looking up {folder!r} on Wikipedia…")
            try:
                wvols, source, reason = wikivolumes.resolve(wnames, shelf, total)
            except Exception as exc:
                wvols, source, reason = None, "", f"lookup failed: {exc}"
            if wvols and args.wiki_preview:
                ks = sorted(wvols, key=int)
                log(f"  would map {len(ks)} volume(s) from {source}: "
                    f"v1={wvols['1']:g} … v{ks[-1]}={wvols[ks[-1]]:g}")
            elif wvols:
                entry["volumes"] = {k: (int(v) if float(v).is_integer() else v)
                                    for k, v in wvols.items()}
                entry["volumeSource"] = f"wikipedia: {source}"
                entry["wikipediaChecked"] = True
                entry.pop("wikipediaNote", None)
                log(f"  mapped {len(wvols)} volume(s) from {source}")
            else:
                if not args.wiki_preview:
                    entry["wikipediaChecked"] = True
                    entry["wikipediaNote"] = reason
                log(f"  no usable Wikipedia map: {reason}")

        volumes, dropped = sanitize_volumes(entry.get("volumes"))
        if dropped:
            entry["droppedVolumes"] = dropped
        got = compute(files, volumes)
        reliable, why = volume_map_is_reliable(volumes, got["vol_files"], got["max_vol"])
        if entry.get("trustVolumes") is True:
            reliable, why = True, ""
        entry["mangadexVolumes"] = len(volumes)
        entry["volumeMapUsable"] = reliable

        # an unusable volume map contributes nothing; chapter files still count,
        # and under-reporting is safe because progress is never lowered
        volume_progress = got["volume"] if reliable else 0.0
        progress = int(max(got["chapter"], volume_progress))          # AniList counts whole chapters
        mode = "+".join(sorted(got["modes"])) or None
        current = float(on_list["progress"]) if on_list else None
        blocked = bool(read_count) and progress <= 0
        rows.append((folder, read_count, len(files), mode, progress, current, alid,
                     blocked or (not reliable and "volume" in got["modes"])))

        if args.bind_all and on_list is None and alid is not None and read_count == 0:
            binds.append((folder, alid))
        if looks_like_a_year(current, names, folder, len(files)):
            fix = (f"fix with: manga-track.py --push --allow-lower --only "
                   f"\"{folder.split(' (')[0][:28]}\"" if progress > 0 else
                   "no usable volume map to compute the real number, so correct it "
                   "by hand on AniList")
            problems.append(f"{folder}: AniList progress {current:g} is a release year "
                            f"off a filename, not a chapter — corrupt. Library computes "
                            f"{progress:g}; {fix}")

        if read_count == 0:
            continue
        if alid is None:
            problems.append(f"{folder}: no AniList id — set anilistId in {args.map.name}")
            continue
        if not reliable and "volume" in got["modes"]:
            problems.append(f"{folder}: volume map unusable ({why}) — add a \"volumes\" "
                            f"block to {args.map.name}"
                            + (f"; using chapter files only, at {progress:g}" if progress > 0
                               else "; nothing to push"))
        elif got["missing"]:
            note = (f" (volume(s) {', '.join(dropped)} dropped as implausible)"
                    if dropped else "")
            problems.append(f"{folder}: no mapping for volume(s) "
                            f"{', '.join(got['missing'])}{note} — progress may be understated")
        if progress <= 0:
            continue
        if current is not None and progress < current and not args.allow_lower:
            problems.append(f"{folder}: AniList is at {current:g}, library computes "
                            f"{progress:g}; left alone")
            continue
        if current is not None and progress == int(current):
            continue
        changes.append((folder, alid, on_list, current, progress))

    width = min(52, max((len(r[0]) for r in rows), default=10))
    print(f"\n{'series':<{width}} {'read':>9} {'mode':>15} {'AniList':>8} "
          f"{'now':>6} {'->':>7}")
    for folder, rc, total, mode, progress, current, alid, flagged in rows:
        flag = "  !" if flagged else ""
        target = f"{progress:g}" if rc else "-"
        print(f"{folder[:width]:<{width}} {rc:>4}/{total:<4} {mode or '-':>15} "
              f"{alid or '-':>8} {current if current is not None else '-':>6} "
              f"{target:>7}{flag}")

    save_json(args.map, tmap)

    added = []
    if binds:
        print()
        verb = "would add" if not args.push else "adding"
        for folder, alid in binds:
            log(f"{verb} {folder} -> AniList {alid} (nothing read yet)")
    if args.push and binds:
        status = STATUS.get(args.status or 5, "PLANNING")
        for folder, alid in binds:
            try:
                api(SAVE, m=int(alid), s=status)
            except (SystemExit, RateLimited) as exc:
                problems.append(f"{folder}: couldn't add it to AniList — {exc}")
                continue
            added.append(folder)
            log(f"added {folder}")
            time.sleep(args.pause)
        if added and not args.no_notify:
            mi.notify("AniList", f"added {len(added)} series with no progress yet")

    done = []
    if not changes:
        log("nothing to update")
    else:
        print()
        for folder, alid, on_list, current, progress in changes:
            verb = "would set" if not args.push else "setting"
            was = f"{current:g}" if current is not None else "not on the list"
            log(f"{verb} {folder}: {was} -> chapter {progress:g}")
    if changes and args.push:
        for folder, alid, on_list, current, progress in changes:
            # progress only: an entry already marked Completed or Paused keeps
            # that status; one that isn't on the list yet is added as Reading
            try:
                if on_list:
                    api(SAVE, m=int(alid), p=int(progress))
                else:
                    api(SAVE, m=int(alid), p=int(progress), s="CURRENT")
            except (SystemExit, RateLimited) as exc:
                problems.append(f"{folder}: AniList didn't take chapter {progress:g} — {exc}")
                continue
            done.append(f"{folder} -> ch {progress:g}")
            log(f"updated {folder}")
            time.sleep(args.pause)
        if done and not args.no_notify:
            mi.notify("AniList", "; ".join(done))

    if problems:
        print()
        for p in problems:
            log("needs a look: " + p)
    if (changes or binds) and not args.push:
        print()
        log(f"nothing was written. re-run with --push to apply "
            f"{len(changes)} update(s) and {len(binds)} addition(s).")
    if args.push:
        parts = []
        if done:
            short = [mi.parse(d.split(' -> ')[0]).series or d.split(' -> ')[0] for d in done[:3]]
            parts.append(f"set {len(done)} series ({', '.join(short)}{'…' if len(done) > 3 else ''})")
        if added:
            parts.append(f"added {len(added)}")
        write_status(summary="; ".join(parts) or "nothing new to set")
    return 0


if __name__ == "__main__":
    sys.exit(main())
