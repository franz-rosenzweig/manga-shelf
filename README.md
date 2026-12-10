# manga-shelf

These are two small scripts for a manga library at home. The first, `manga-import`, takes manga
that a torrent client has finished downloading and files it into the library the way Komga likes
it, one folder per series with every file named `Series vNN.cbz`. The second, `manga-track`, keeps
an AniList list up to date with what's actually been read, which is harder than it sounds, because
AniList counts chapters and a shelf like this is mostly volumes.

I run both from cron on a small Linux server at home, next to [Komga](https://komga.org) and the
torrent client. They're plain Python with no extra packages, and they share one settings file and
one state folder.

## manga-import

Downloads come with all kinds of names: `Moonlit Harbor v05 (2021) (Digital) (SomeGroup).cbz`,
`Moonlit.Harbor.Vol.05.cbz`, or a folder called `Chapters` full of files like `341.cbz`. Komga
groups books by folder, so dropping those straight into the library gives you the same series
three times. Every few minutes this script looks at the folder where finished downloads land and
copies anything new into the library under a clean name, in the right series folder.

It COPIES, it never moves, which means the torrent client keeps seeding the original. Once you're
done seeding, you delete the download yourself. It also leaves a file alone until it hasn't
changed for 2 minutes, and if your client has an "incomplete downloads" folder, turn it on, so
nothing shows up in the finished folder halfway through.

### How it names things

- Release tags in `( )`, `[ ]` and `{ }` are dropped. The one exception is a title that's itself in
  brackets at the start, like `[Starlit Stage] v01`: when nothing else names the series, that's the title.
- `v1`, `Vol. 01` and `Volume_01` become `v01`. The padding follows the source, with at least two
  digits, and an omnibus `v08-09-10` becomes `v08-10`.
- `ch. 5`, `c5`, `#5` or a bare trailing number (`Moonlit Harbor 148`) become `c148`.
- A file with neither is a one-shot and keeps just the series title.
- A file with no title in its own name (`Chapter 001.cbz`, `341.cbz`) takes it from its folder.
  Packaging folders like `Chapters`, `Volumes` or `Extras` are skipped on the way up, so
  `Moonlit Harbor/Chapters/341.cbz` goes to Moonlit Harbor and not to a series called Chapters.
- `Moonlit.Harbor.v01` style names, with dots for spaces, are read as words.

A cover (`cover.jpg`, `folder.jpg` and so on) next to a release gets copied too, but only when the
series folder doesn't have one yet.

### How it finds the series folder

Each title is boiled down to a key: lower case, with the tags, years, edition words ("Deluxe",
"Omnibus", "Perfect Edition"), volume ranges and punctuation taken out. That means
`Moonlit Harbor v05 (2021) (Digital) (SomeGroup)` finds an existing `Moonlit Harbor (2018-2023)`
folder by itself. When there's no folder with that key yet, it makes a new one.

Where that goes wrong is a series that arrives under another name, a Japanese title for a folder
named in English, say. Then you'll get a second folder. To fix it, edit `series-map.json` in the
state folder and point the key at the folder you want:

```json
{
  "tsuki no minato": "Moonlit Harbor"
}
```

Then move the stray files over by hand, and every later volume follows the map. The script adds
to this file on its own as it files things, and `--explain` shows you the key for any name.
There's a small example in `examples/series-map.example.json`.

### What it never does

- It never overwrites. If a volume or chapter number is already in the series folder, under any
  filename, the new one is skipped and reported, so a second release of the same volume never
  replaces the one on the shelf.
- It never moves or changes anything in the download folder.
- It stops before it would leave less than 2 GB free on the library disk, and says so.
- With `--dry-run` it copies nothing and leaves its own state files as they are.

Anything it can't handle (a file type it doesn't know, a name with no series in it, a copy that
failed) is reported once, and then again only if the report didn't go out.

## manga-track

AniList counts CHAPTERS, and "volume 5 read" isn't "chapter 5". Volume 5 of a weekly series can
easily end at chapter 45. So to tell AniList how far you are, the script has to know where every
volume ends. It asks [MangaDex](https://mangadex.org) first, which has volume-to-chapter data for
a lot of series, and when MangaDex has nothing useful (it strips official chapters for many
licensed series), it reads the volume tables in Wikipedia's "List of ... chapters" articles. Each
lookup is done once and the answer is kept in `track-map.json`, so a normal run only asks AniList
and Komga, plus MangaDex and Wikipedia for a series it hasn't seen before.

What's been read comes from Komga. Komga keeps read progress per account, so if you read on an
e-reader that syncs as one account and in the web reader as another, give the script an API key
for each and it puts them together. The chapter numbers come from the filenames, read with the
importer's own parser, and never from a number some other app worked out.

Then it prints a table with every series: how many files are read, whether they're volumes or
chapters, the AniList id, where AniList is now and where the library says it should be. A `!` at
the end of a row means that series needs a look, and the reasons are listed below the table.

### The map

`track-map.json` has one entry per series folder. The script fills it in as it goes, and you can
edit it. Anything you write by hand is kept.

```json
{
  "Moonlit Harbor - Deluxe Edition": {
    "anilistId": 100000,
    "volumes": {"1": 16, "2": 34},
    "note": "deluxe edition, 2 original volumes per book"
  }
}
```

These are the fields worth editing:

| Field | What it does |
|---|---|
| `anilistId` | The series on AniList (the number in its anilist.co/manga/... address). Set it when MangaDex found the wrong one or none. |
| `volumes` | Volume number to the LAST chapter in that volume. |
| `skip` | `true` leaves the series out completely. |
| `searchTitle` | Another name to look for on Wikipedia, when the folder name finds nothing. |
| `trustVolumes` | `true` uses your `volumes` block even when the checks below would refuse it. |
| `note` | Anything you want to remember. |

The rest (`mangadexId`, `mangadexTitle`, `volumeSource`, `volumeMapUsable`, `mangadexVolumes`,
`wikipediaChecked`, `wikipediaNote`, `lookupFailed`, `droppedVolumes`) is the script keeping
notes on what it looked up. A series MangaDex couldn't match is marked `lookupFailed` and isn't
tried again until you run with `--refresh`, so fix the name or the id first. There's a longer
example in `examples/track-map.example.json`.

An omnibus, perfect, deluxe or box-set edition puts several original volumes in one book, which
means Wikipedia's volume list doesn't describe it. The script won't use Wikipedia for a folder
with one of those words in its name, and asks you for a `volumes` block instead.

## The safety rules

These are the reason the scripts look the way they do, so I'd keep them.

- **Nothing goes to AniList without `--push`.** A plain run only reads, prints the table and says
  what it would change. It does save what it looked up in `track-map.json`.
- **Progress never goes down.** If AniList is already ahead of what the library says, the series
  is reported and left alone. A wrong number that went up would stick, and a wrong number that went
  down would throw away real progress, so the only way to lower it is `--allow-lower`, on purpose.
- **A doubtful mapping is reported, never guessed.** A volume map isn't used when MangaDex only
  has a stub volume or two, when it covers too little of the shelf, when its chapter numbers are on
  another scale (volume 4 "ending" at chapter 0.14), or when the numbers go backwards. A Wikipedia
  map is only used when its volumes and chapters run on without gaps, cover nearly the whole shelf,
  have a believable number of chapters per volume and don't go past AniList's own chapter count.
  Under-reporting is the safe side here, since a later run can always go up.
- **A release year isn't a chapter.** If AniList's progress for a series looks like a release
  year (2019, say) rather than a chapter, it's reported as corrupt, with the command that fixes it.
- **Status is left alone.** The script only sets progress. A series it adds to your list gets
  Reading when there's progress and Plan to read when there isn't (`--status` changes that one).
- **The importer never overwrites and never moves**, as above, and `--dry-run` writes nothing.

## What it needs

- Python 3.9 or newer on Linux. Nothing to install with pip.
- For `manga-track`: Komga with an API key for each account you read with, and an AniList
  account. MangaDex and Wikipedia are read without an account.
- Optional for `manga-import`: with Komga's address and an admin account's key, it asks Komga to
  scan the library as soon as it has copied something, so a new volume shows up without waiting
  for Komga's own scan.

## Setting it up

```bash
git clone https://github.com/franz-rosenzweig/manga-shelf
cd manga-shelf
cp settings.example.env settings.env   # then fill in your folders, Komga and the token file
```

Settings come from the environment first and `settings.env` second, so you can try things on
copies without touching the file:

| Setting | What it is |
|---|---|
| `MANGA_SRC` | The folder your torrent client puts finished manga in. Only read, never changed. |
| `MANGA_LIBRARY` | The library, one folder per series. |
| `MANGA_STATE_DIR` | Where the maps, ledgers and locks live. Default `~/.local/state/manga-shelf`. |
| `KOMGA_URL` | Komga's address, for example `http://localhost:25600`. |
| `KOMGA_API_KEYS` | One or more Komga API keys, separated by commas. |
| `KOMGA_ROOT` | Optional: the library's path as Komga sees it, if Komga runs in Docker with another mount point. |
| `ANILIST_TOKEN_FILE` | A file with your AniList token. Default `<state folder>/anilist-token`. |
| `NOTIFY_CMD` | Optional: run as `$NOTIFY_CMD "<title>" "<message>"` when something happened. |
| `STATUS_FILE` | Optional: `manga-track` leaves a one-line JSON summary of each `--push` run here. |

**The Komga keys.** In Komga, open the account settings and make an API key. Do it for every
account you read with, because each one only sees its own progress. A key for a plain (not admin)
account works fine.

**The AniList token.** AniList gives tokens to apps you register yourself, so:

1. Go to [anilist.co/settings/developer](https://anilist.co/settings/developer), make a new client
   and set its redirect URL to `https://anilist.co/api/v2/oauth/pin`.
2. Open `https://anilist.co/api/v2/oauth/authorize?client_id=YOUR_CLIENT_ID&response_type=token`,
   approve it, and copy the token it shows you.
3. Paste it into the token file and keep the file private (`chmod 600`).

The file can hold just the token, or JSON like `{"access_token": "...", "expires_at": 1798761600}`.
With `expires_at` (Unix time) the script tells you plainly when the token has run out instead of
waiting for AniList to refuse it. These tokens last a year.

**Notifications.** `NOTIFY_CMD` is any command that takes a title and a message, so it can be a
little script around ntfy, Apprise, signal-cli or mail. Left unset, the message goes to stderr.
The importer stays quiet when there's nothing new, and `manga-track` only sends one after a
`--push` run that changed something.

Try both by hand first:

```bash
python3 manga-import.py --dry-run          # what would be copied, writes nothing
python3 manga-track.py                     # the table and what would change, writes nothing to AniList
```

When that looks right, add them to cron. Each script has its own lock, so a slow run is never
started twice:

```
*/10 * * * * python3 /path/to/manga-shelf/manga-import.py >> ~/manga-shelf.log 2>&1
25 * * * *   python3 /path/to/manga-shelf/manga-track.py --push >> ~/manga-shelf.log 2>&1
```

## Using it

`manga-import.py`

- `--dry-run` shows what would be copied and writes nothing.
- `--explain "NAME" ...` shows how names would be read and which folder they'd go to. A name can be
  a path inside the download folder, like `"Some Release/Chapters/341.cbz"`. It changes nothing.
- `--verbose` also logs files it skipped and why.
- `--min-age SEC` is how long a file has to be left alone before it's copied (default 120).
- `--no-notify` keeps it from running `NOTIFY_CMD`.
- `--src`, `--dst` and `--state-dir` override `MANGA_SRC`, `MANGA_LIBRARY` and `MANGA_STATE_DIR`.

`manga-track.py`

- With no options it prints the table and what it would change, and writes nothing to AniList.
- `--push` adds series to your AniList list and sets their progress.
- `--bind-all` also adds series with nothing read yet, so the whole library shows up on AniList,
  with the status from `--status N` (1 reading, 2 completed, 3 on hold, 4 dropped, 5 plan to read,
  the default).
- `--only TEXT` only looks at series whose folder name contains TEXT.
- `--refresh` looks up series again that have no volume map, after you've fixed a name or an id.
- `--allow-lower` lets a `--push` lower progress that's higher on AniList.
- `--no-wiki` doesn't ask Wikipedia, and `--wiki-preview` shows what Wikipedia would give without
  keeping any of it.
- `--pause SEC` is the wait between AniList writes (default 1.5), since AniList limits bursts.
- `--map FILE` and `--state-dir DIR` use another map or state folder.
- `--no-notify` keeps it from running `NOTIFY_CMD`.

`wikivolumes.py "Some Series" --volumes 20` looks up one series on Wikipedia and prints the map
it would use, or the reason it wouldn't.

## The state folder

Everything the scripts remember is in `MANGA_STATE_DIR`:

- `series-map.json`: which library folder each series key goes to (edit it, see above).
- `processed.json`: what's already been copied, by path, size and time. An entry goes away when
  its download does.
- `flagged.json`: what's already been reported, so it's only reported once.
- `track-map.json`: the AniList map (edit it, see above).
- `.lock`, `.track.lock`: so two runs never overlap.

These files describe your own library, so they stay out of the repo (the `.gitignore` covers
them), and so does `settings.env`.

## License

MIT, see [LICENSE](LICENSE).
