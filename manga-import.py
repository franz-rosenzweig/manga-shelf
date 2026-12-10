#!/usr/bin/env python3
"""manga-import.py — copy finished manga downloads into a manga library.

Source  MANGA_SRC (or --src): the folder your torrent client puts finished
        manga downloads in. Turn on the client's incomplete-download folder,
        so nothing appears here until a torrent is done.
Target  MANGA_LIBRARY (or --dst): <Series>/<Series> vNN.cbz, one folder per
        series, the layout Komga and similar readers expect. With KOMGA_URL
        and KOMGA_API_KEYS set, it asks Komga to scan the library after a copy,
        instead of waiting for Komga's own scan.

Files are COPIED, never moved, so the torrent client keeps seeding the
original. Delete the download by hand once you are done seeding.

Naming. Release tags in ( ) [ ] { } are dropped, except a title that is itself
in brackets at the start ("[Starlit Stage] v01"), used when nothing else names
the series. "v1", "Vol. 01", "Volume_01"
become vNN (padding follows the source, minimum two digits). "ch. 5", "c5",
"#5" or a bare trailing number ("Moonlit Harbor 148") become cNNN. A file with
neither is a one-shot and keeps just the series title. A file whose own name
has no title ("Chapter 001.cbz") takes it from its folder.

Learning. series-map.json remembers which library folder each series key was
filed under. Keys are the title lower-cased with tags, years, edition words and
punctuation removed, so "Moonlit Harbor v05 (2021) (Digital) (SomeGroup)"
finds an existing "Moonlit Harbor (2018-2023)" folder by itself. When it
cannot — a Japanese title arriving for a folder named in English, say — it
creates a new folder. Fix that by editing series-map.json:
    "tsuki no minato": "Moonlit Harbor"
then move the stray files; every later volume follows the map.

Never overwrites. A volume/chapter number already present in the target folder
(under any release's filename) is skipped and reported, so a second release of
the same volume never replaces the one on the shelf.

State, all in MANGA_STATE_DIR (or --state-dir, default
~/.local/state/manga-shelf): series-map.json (above), processed.json (what has
been copied, keyed on source path + size + mtime; entries vanish when the
download does), flagged.json (what has already been reported as needing a
manual look, so it is reported once), .lock.

Settings come from the environment first and settings.env beside this script
second (see settings.example.env). NOTIFY_CMD, when set, is run as
NOTIFY_CMD "<title>" "<message>" once per run that did something; without it
the message goes to stderr.

Usage:
  manga-import.py [--dry-run] [--verbose] [--no-notify] [--min-age SEC]
                  [--src DIR] [--dst DIR] [--state-dir DIR]
  manga-import.py --explain "Moonlit Harbor v12 (2024) (Digital) (SomeGroup).cbz" ...
      shows how names would be parsed and where they would be filed; changes nothing
"""
import argparse
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

ARCHIVE_EXT = {".cbz", ".cbr", ".cb7", ".zip", ".rar", ".epub"}
# sharer residue that is never worth a report
QUIET_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".txt", ".nfo", ".url", ".sfv",
             ".md5", ".sha1", ".xml", ".json", ".torrent", ".part", ".html", ".ds_store"}
COVER_NAMES = ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "folder.png", "poster.jpg")
MIN_FREE_BYTES = 2 * 1024 ** 3   # refuse to fill the library disk to the brim

TAGS_RE = re.compile(r"\s*(?:\([^)]*\)|\[[^\]]*\]|\{[^}]*\})")
# the range part repeats, so a three-volume omnibus "v08-09-10" keeps its last
# volume instead of being read as v08-09 and quietly losing v10
VOL_RE = re.compile(
    r"(?:^|(?<=[\s\-,.]))(?:volume|vol\.?|v|tome)\s*(\d+(?:\.\d+)?)"
    r"((?:\s*-\s*v?\d+)+)?(?=$|[\s\-,.:;)])",
    re.I)
CH_RE = re.compile(
    r"(?:^|(?<=[\s\-,.]))(?:chapter|chap\.?|ch\.?|c|#)\s*(\d+(?:\.\d+)?)(?=$|[\s\-,.:;)])",
    re.I)
TRAIL_NUM_RE = re.compile(r"(?:^|\s)(\d+(?:\.\d+)?)$")
EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,5}$")

# only for matching keys, never for display
EDITION_RE = re.compile(
    r"\b(?:the complete (?:manga )?collection|complete (?:collection|edition)|perfect edition|"
    r"omnibus(?: edition)?|deluxe(?: edition)?|collector'?s edition|digital colou?red|"
    r"colou?red(?: edition)?|colou?r edition|remastered|edited)\b", re.I)
RANGE_RE = re.compile(r"\bv?\d{1,3}\s*-\s*v?\d{1,3}\b")          # v01-v27, 01-10
YEAR_RE = re.compile(r"\b(?:19|20)\d{2}(?:\s*-\s*(?:19|20)\d{2})?\b")


# ------------------------------------------------------------- settings

def load_settings():
    """KEY=value lines from settings.env beside this script, for what the
    environment leaves unset."""
    try:
        lines = (HERE / "settings.env").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), os.path.expanduser(value))


def setting_path(name, default=None):
    value = os.environ.get(name, "").strip()
    return Path(os.path.expanduser(value)) if value else default


def default_state_dir():
    return setting_path("MANGA_STATE_DIR", Path.home() / ".local" / "state" / "manga-shelf")


# --------------------------------------------------------------- naming

class Parsed:
    __slots__ = ("series", "vol", "vol_num", "ch", "ch_num")

    def __init__(self):
        self.series = ""
        self.vol = self.vol_num = self.ch = self.ch_num = None

    @property
    def number(self):
        """what makes two files 'the same volume/chapter'"""
        return (self.vol_num, self.ch_num)


def pad(digits, width):
    whole, _, frac = digits.partition(".")
    return whole.zfill(width) + ("." + frac if frac else "")


def clean_series(text):
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" -–—,:;._")


def parse(name):
    """Split a file or folder name into series / volume / chapter."""
    stem, ext = os.path.splitext(name)
    if not (stem and EXT_RE.match(ext)):
        stem = name
    base = TAGS_RE.sub(" ", stem).replace("_", " ")
    if base.count(".") > base.count(" "):
        # "Moonlit.Harbor.v01" style: dots stand in for spaces. Only between
        # letters, or a digit and a letter, so a decimal chapter like c155.5
        # and an extension-looking fragment are left alone.
        base = re.sub(r"(?<=[A-Za-z])\.(?=[A-Za-z0-9])|(?<=[0-9])\.(?=[A-Za-z])", " ", base)
    base = re.sub(r"\s+", " ", base).strip().rstrip(" -–—,:;._")

    p = Parsed()
    cut = None
    mv = VOL_RE.search(base)
    mc = CH_RE.search(base)
    if mv:
        digits = mv.group(1)
        width = max(2, len(digits.partition(".")[0]))
        p.vol = "v" + pad(digits, width)
        p.vol_num = float(digits)
        # "v12.5- 10 Years Later" is a bonus volume with a title, not a range to
        # volume 10, so a trailing number is only a range end when a word does
        # not follow it, and when the start volume is a whole number
        tail = base[mv.end():]
        looks_like_range = (mv.group(2) and "." not in digits
                            and not re.match(r"\s*[A-Za-z]", tail))
        if looks_like_range:
            last = re.findall(r"\d+", mv.group(2))[-1]
            p.vol += "-" + last.zfill(width)
            p.vol_num = (float(digits), float(last))

        cut = mv.start()
    if mc:
        digits = mc.group(1)
        width = max(3, len(digits.partition(".")[0]))
        p.ch = "c" + pad(digits, width)
        p.ch_num = float(digits)
        cut = mc.start() if cut is None else min(cut, mc.start())
    if not mv and not mc:
        mt = TRAIL_NUM_RE.search(base)
        if mt:
            digits = mt.group(1)
            p.ch = "c" + pad(digits, max(3, len(digits.partition(".")[0])))
            p.ch_num = float(digits)
            cut = mt.start()
    p.series = clean_series(base[:cut] if cut is not None else base)
    if not p.series and (mv or mc):
        # "v01_Some Title - ..." puts the number first and the title after it
        p.series = clean_series(base[max(m.end() for m in (mv, mc) if m):])
    if p.series and not (mv or mc) and re.fullmatch(r"\d+(?:\.\d+)?", p.series):
        # "341.(2019).(Digital).cbz" is chapter 341 of whatever folder holds
        # it; the folder walk below supplies the series
        p.ch = "c" + pad(p.series, max(3, len(p.series.partition(".")[0])))
        p.ch_num = float(p.series)
        p.series = ""
    return p


# folder names that describe packaging, not a work
GENERIC_DIR_RE = re.compile(
    r"^(?:chapters?|ch|volumes?|vols?|extras?|specials?|omake|bonus|scans?|raws?|"
    r"eng(?:lish)?|digital|manga|comics?|cbz|files?|\d+(?:\.\d+)?)$", re.I)


def series_from_parents(rel):
    """Series title for a file whose own name has none, from its folders.

    Walks from the file's folder up to the download root and takes the first
    folder that reads as a title. Packaging folders are skipped, so
    "Moonlit Harbor (Tsuki no Minato)/Chapters/341.cbz" resolves to Moonlit
    Harbor rather than a series called Chapters, while
    "Manga Pack/Paper Lanterns/v01.cbz" still resolves to Paper Lanterns, not
    Manga Pack.
    """
    for parent in rel.parents:
        if not parent.name:
            continue
        candidate = parse(parent.name).series
        if candidate and not GENERIC_DIR_RE.match(candidate):
            return candidate
    return ""


LEAD_BRACKET_RE = re.compile(r"^\s*\[([^\]]+)\]")
NOT_A_TITLE_RE = re.compile(r"^(?:digital|scan(?:s|lation)?|eng(?:lish)?|complete|v?\d+(?:\s*-\s*v?\d+)?|"
                            r"(?:19|20)\d{2}(?:\s*-\s*(?:19|20)\d{2})?)$", re.I)


def bracket_title(name):
    """A title written in square brackets at the start of a name: "[Starlit Stage] v01 (2023)".

    Brackets usually hold a release group ("[Group] Moonlit Harbor v01"), so parse() drops them,
    which leaves nothing at all of a series whose own title is in brackets. Only used when
    neither the name nor the folders gave a title (series_for)."""
    m = LEAD_BRACKET_RE.match(name)
    if not m:
        return ""
    title = clean_series(m.group(1).replace("_", " "))
    if not title or NOT_A_TITLE_RE.match(title) or GENERIC_DIR_RE.match(title):
        return ""
    return title


def series_for(rel):
    """(series, how): from the file's own name, else its folders, else a bracketed title."""
    p = parse(rel.name)
    if p.series:
        return p.series, ""
    series = series_from_parents(rel)
    if series:
        return series, "  (title taken from folder)"
    for part in [rel] + [q for q in rel.parents if q.name]:
        series = bracket_title(part.name)
        if series:
            return series, "  (title taken from [brackets])"
    return "", ""


def series_key(text):
    t = TAGS_RE.sub(" ", text).replace("_", " ")
    t = EDITION_RE.sub(" ", t)
    t = RANGE_RE.sub(" ", t)
    stripped = YEAR_RE.sub(" ", t)

    def squash(s):
        s = s.lower().replace("&", " and ")
        s = re.sub(r"^\s*the\s+", "", s)
        s = re.sub(r"[^a-z0-9]+", " ", s)
        return " ".join(s.split())

    return squash(stripped) or squash(t)   # a title that *is* a year keeps it


def safe_name(s):
    s = re.sub(r"[/\\\x00]", "", s).replace(":", " -")
    return re.sub(r"\s+", " ", s).strip() or "Untitled"


def dest_filename(series, p, ext):
    parts = [series] + [x for x in (p.vol, p.ch) if x]
    return safe_name(" ".join(parts)) + ext.lower()


class Library:
    def __init__(self, dst, smap):
        self.dst = dst
        self.smap = smap
        self.folders = {d.name: series_key(d.name)
                        for d in dst.iterdir() if d.is_dir() and not d.name.startswith(".")}
        self._numbers = {}

    def resolve(self, series, key):
        """-> (folder name, how) where how is map | exact | prefix | new"""
        mapped = self.smap.get(key)
        if mapped and mapped in self.folders:
            return mapped, "map"
        exact = sorted(n for n, k in self.folders.items() if k == key)
        if exact:
            return exact[0], "exact"
        prefix = sorted(n for n, k in self.folders.items()
                        if k.startswith(key + " ") or key.startswith(k + " "))
        if len(prefix) == 1:
            return prefix[0], "prefix"
        return safe_name(series), "new"

    def numbers(self, folder):
        """volume/chapter numbers already shelved in a folder -> filename"""
        if folder not in self._numbers:
            found = {}
            d = self.dst / folder
            if d.is_dir():
                for f in sorted(d.iterdir()):
                    if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in ARCHIVE_EXT:
                        found.setdefault(parse(f.name).number, f.name)
            self._numbers[folder] = found
        return self._numbers[folder]

    def remember(self, folder, number, filename):
        self.folders.setdefault(folder, series_key(folder))
        self.numbers(folder)[number] = filename


# ---------------------------------------------------------------- helpers

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def log(msg):
    print(f"{time.strftime('%F %T')} manga-import: {msg}", flush=True)


def notify(title, message):
    """Run NOTIFY_CMD "<title>" "<message>", or print to stderr when it is
    unset. -> True when the message went out."""
    cmd = os.environ.get("NOTIFY_CMD", "").strip()
    if not cmd:
        print(f"{title}: {message}", file=sys.stderr, flush=True)
        return True
    try:
        argv = shlex.split(cmd)
        argv[0] = os.path.expanduser(argv[0])
        done = subprocess.run(argv + [title, message], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=120)
    except (ValueError, IndexError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"NOTIFY_CMD failed ({exc}), would have sent: {title}: {message}",
              file=sys.stderr, flush=True)
        return False
    return done.returncode == 0


def komga_scan(dst):
    """Ask Komga to scan the library now, so a new volume shows up without waiting for Komga's
    own scan. Needs KOMGA_URL and KOMGA_API_KEYS (an admin account's key may scan); KOMGA_ROOT is
    the library's path as Komga sees it, if that differs. Quiet when unset or unreachable."""
    import urllib.request
    url = os.environ.get("KOMGA_URL", "").strip().rstrip("/")
    keys = [k.strip() for k in os.environ.get("KOMGA_API_KEYS", "").split(",") if k.strip()]
    if not (url and keys):
        return None
    root = (os.environ.get("KOMGA_ROOT", "").strip() or str(dst)).rstrip("/")
    for key in keys:
        head = {"X-API-Key": key}
        try:
            with urllib.request.urlopen(urllib.request.Request(url + "/api/v1/libraries", headers=head), timeout=20) as r:
                lib = next(l for l in json.load(r) if l["root"].rstrip("/") == root)
            urllib.request.urlopen(urllib.request.Request(
                f"{url}/api/v1/libraries/{lib['id']}/scan", method="POST", headers=head), timeout=20).close()
            return True
        except Exception:
            continue
    return False


def copy_atomic(src, dest):
    tmp = dest.with_name("." + dest.name + ".part")
    try:
        shutil.copyfile(src, tmp)
        if tmp.stat().st_size != src.stat().st_size:
            raise OSError("size mismatch after copy")
        os.chmod(tmp, 0o664)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def find_cover(src_dir):
    for name in COVER_NAMES:
        for f in src_dir.iterdir():
            if f.is_file() and f.name.lower() == name:
                return f
    return None


def has_cover(folder):
    return any(f.name.lower().startswith("cover.") for f in folder.iterdir() if f.is_file())


def explain(names, dst, smap):
    """--explain: NAME may be a bare filename or a path relative to the
    download folder, e.g. "Torrent Folder/Chapters/341.cbz"."""
    lib = Library(dst, smap)
    for name in names:
        rel = Path(name)
        p = parse(rel.name)
        series, via = series_for(rel)
        key = series_key(series) if series else ""
        folder, how = lib.resolve(series, key) if key else ("?", "no series in name or folders")
        ext = rel.suffix if EXT_RE.match(rel.suffix) else ".cbz"
        dest = dest_filename(series, p, ext) if series else "?"
        dup = lib.numbers(folder).get(p.number) if how != "new" and series else None
        print(f"{name}\n  series={series!r}{via} key={key!r} vol={p.vol} ch={p.ch}\n"
              f"  -> {folder}/{dest}  [{how}]" + (f"  DUPLICATE of {dup}" if dup else ""))


def main():
    load_settings()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="show what would happen, write nothing")
    ap.add_argument("--verbose", action="store_true", help="also log skips and no-ops")
    ap.add_argument("--no-notify", action="store_true", help="never run NOTIFY_CMD")
    ap.add_argument("--min-age", type=int, default=120, metavar="SEC",
                    help="leave files modified less than SEC seconds ago alone (default 120)")
    ap.add_argument("--src", type=Path, default=setting_path("MANGA_SRC"),
                    help="finished downloads (default: MANGA_SRC)")
    ap.add_argument("--dst", type=Path, default=setting_path("MANGA_LIBRARY"),
                    help="the library (default: MANGA_LIBRARY)")
    ap.add_argument("--state-dir", type=Path, default=default_state_dir(),
                    help="maps and ledgers (default: MANGA_STATE_DIR or ~/.local/state/manga-shelf)")
    ap.add_argument("--explain", nargs="+", metavar="NAME", help="parse these names and exit")
    args = ap.parse_args()

    if args.dst is None:
        sys.exit("manga-import: set MANGA_LIBRARY (or pass --dst); see settings.example.env")
    if not args.dst.is_dir():
        log(f"library folder missing: {args.dst}")
        return 1
    state = args.state_dir
    smap_path = state / "series-map.json"
    smap = load_json(smap_path, {})

    if args.explain:
        explain(args.explain, args.dst, smap)
        return 0

    if args.src is None:
        sys.exit("manga-import: set MANGA_SRC (or pass --src); see settings.example.env")
    if not args.src.is_dir():
        log(f"source folder missing: {args.src}")
        return 1

    state.mkdir(parents=True, exist_ok=True)
    lock_fh = open(state / ".lock", "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0   # previous run still copying

    ledger_path = state / "processed.json"
    flagged_path = state / "flagged.json"
    ledger = load_json(ledger_path, {})
    flagged = load_json(flagged_path, {})
    lib = Library(args.dst, smap)
    verbose = args.verbose or args.dry_run
    now = time.time()

    copied = []        # (folder, label, new_folder)
    dups = []          # "Series vNN (already there as ...)"
    new_flags = {}     # rel -> reason (not yet reported)
    covers_wanted = {} # dest folder -> source dir
    seen = set()

    for path in sorted(args.src.rglob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        rel = str(path.relative_to(args.src))
        seen.add(rel)
        ext = path.suffix.lower()
        if ext in QUIET_EXT:
            continue
        if ext not in ARCHIVE_EXT:
            if rel not in flagged:
                new_flags[rel] = f"unsupported type {ext or '(none)'}"
            continue

        st = path.stat()
        entry = ledger.get(rel)
        if entry and entry.get("size") == st.st_size and entry.get("mtime") == int(st.st_mtime):
            continue
        if now - st.st_mtime < args.min_age:
            if verbose:
                log(f"settling, try later: {rel}")
            continue

        p = parse(path.name)
        series, _ = series_for(path.relative_to(args.src))
        if not series:
            if rel not in flagged:
                new_flags[rel] = "cannot tell which series this is"
            continue

        key = series_key(series)
        folder, how = lib.resolve(series, key)
        dest_dir = args.dst / folder
        dest = dest_dir / dest_filename(series, p, ext)
        label = " ".join(x for x in (p.vol, p.ch) if x) or "one-shot"

        already = lib.numbers(folder).get(p.number)
        if dest.exists() or already:
            dups.append(f"{series} {label} (already there as {already or dest.name})")
            if verbose:
                log(f"duplicate, skipped: {rel} -> {folder}/{already or dest.name}")
            if not args.dry_run:
                ledger[rel] = {"size": st.st_size, "mtime": int(st.st_mtime),
                               "status": "duplicate", "dest": f"{folder}/{already or dest.name}"}
            continue

        if shutil.disk_usage(args.dst).free < st.st_size + MIN_FREE_BYTES:
            if "(disk)" not in flagged:
                new_flags["(disk)"] = f"library disk nearly full, stopped before {rel}"
            break

        log(f"{'would copy' if args.dry_run else 'copy'} [{how}] {rel} -> {folder}/{dest.name}")
        if not args.dry_run:
            try:
                dest_dir.mkdir(mode=0o775, exist_ok=True)
                os.chmod(dest_dir, 0o775)
                copy_atomic(path, dest)
            except OSError as exc:
                log(f"copy failed: {rel}: {exc}")
                if rel not in flagged:
                    new_flags[rel] = f"copy failed: {exc}"
                continue
            ledger[rel] = {"size": st.st_size, "mtime": int(st.st_mtime),
                           "status": "copied", "dest": f"{folder}/{dest.name}"}
            flagged.pop(rel, None)    # flagged on an earlier run, shelved now
            smap[key] = folder
        copied.append((folder, label, how == "new"))
        lib.remember(folder, p.number, dest.name)
        covers_wanted.setdefault(folder, path.parent)

    # a release folder's cover.jpg is worth taking when the shelf has none
    for folder, src_dir in covers_wanted.items():
        cover = find_cover(src_dir)
        dest_dir = args.dst / folder
        if cover and dest_dir.is_dir() and not has_cover(dest_dir):
            target = dest_dir / ("cover" + cover.suffix.lower())
            log(f"{'would copy' if args.dry_run else 'copy'} cover -> {folder}/{target.name}")
            if not args.dry_run:
                try:
                    copy_atomic(cover, target)
                except OSError as exc:
                    log(f"cover copy failed: {folder}: {exc}")

    # forget downloads that are gone, and flags the user has dealt with
    for rel in [r for r in ledger if r not in seen]:
        del ledger[rel]
    for rel in [r for r in flagged if r != "(disk)" and r not in seen]:
        del flagged[rel]
    if "(disk)" in flagged and "(disk)" not in new_flags:
        del flagged["(disk)"]

    if not args.dry_run:
        save_json(ledger_path, ledger)
        save_json(smap_path, smap)
        if copied and komga_scan(args.dst) is False:
            log("komga scan not asked: no key could; Komga's own scan will find them")

    # one notification per run, only when something happened
    parts = []
    if copied:
        by_folder = {}
        for folder, label, is_new in copied:
            labels, was_new = by_folder.setdefault(folder, ([], False))
            labels.append(label)
            by_folder[folder] = (labels, was_new or is_new)
        parts.append(f"copied {len(copied)}: " + "; ".join(
            f"{folder}{' (new)' if is_new else ''}: {', '.join(labels)}"
            for folder, (labels, is_new) in by_folder.items()))
    if dups:
        parts.append("already in library: " + "; ".join(dups))
    if new_flags:
        parts.append(f"{len(new_flags)} need a look: " + "; ".join(
            f"{rel} — {why}" for rel, why in new_flags.items()))
    if parts:
        msg = " · ".join(parts)
        log(f"summary: {msg}")
        if args.dry_run:
            delivered = False
        elif args.no_notify:
            delivered = True      # the log line is the delivery
        else:
            delivered = notify("Manga", msg)
        # only remember a flag as reported if the alert actually went out,
        # otherwise it is raised again next run
        if new_flags and delivered:
            flagged.update(new_flags)
    if not args.dry_run:
        save_json(flagged_path, flagged)
    return 0


if __name__ == "__main__":
    sys.exit(main())
