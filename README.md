# Album Picker

Picks an "album of the day" at random from your folder of downloaded, not-yet-listened-to albums and, if you like, posts it to a Discord channel, to Bluesky, or to both. Albums are never picked twice: once you've listened to one, you move it into your main library and it's gone from the queue for good.

## The story

If you are like me, you have plundered Bandcamp and perhaps even downloaded some obscure shoegazer EPs from a special source and now have hundreds or perhaps thousands of unlistened albums in your download folder. My download folder got so unweidly that I needed a tool to help me pick what to play next and decided to whip up a pair of python scripts to scan my Download folder for albums and then a second one to randomly pick one from the CSV created by the previous script. Eventually this turned into a launchable Windows exe file to harmonize the scripts into a single GUI, rather than running scripts from a terminal window.

The Discord feature is if you want to spam your music nerd friends in a Discord channel. 

## How it works

Point Album Picker at your downloads (or "incoming") folder, laid out as `<incoming>/<Artist>/<Album>/`. It scans those folders into a queue (`albums.csv`). This does require you to organize your Downloads folder into a structured format. 

Each pick removes that album from the queue for good, and it's never picked again. The idea is that after you've listened to the day's album, you move its folder out of the incoming folder and into your main music library. Album Picker doesn't move anything itself; that step is yours.

The queue only ever holds albums you haven't heard yet. Picks are also logged to `played.csv`, so an album you picked but haven't moved yet still won't come back when you refresh.

## Requirements

- For the Windows app: Windows 11, or Windows 10 with Microsoft's [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/). The `.exe` needs nothing else.
- To run or build the app from source: Python 3.10 or later and the package in `requirements-gui.txt`
- For the command-line scripts: Python 3.10 or later on any system, nothing to `pip install`
- A Discord webhook URL, if you want picks posted to Discord (optional)
- A Bluesky account and an app password for it, if you want picks posted to Bluesky (optional)
- An Anthropic API key, if you want a short AI comment about each album added to the post (optional)

## Setup

1. Clone the repo:
   ```bash
   git clone https://github.com/<your-username>/album-picker.git
   cd album-picker
   ```
2. *(Optional, for Discord)* Copy `.env.example` to `.env` and paste in your webhook URL:
   ```
   DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
   ```
   `.env` is git-ignored, so keep the URL there and never in the code. A real `DISCORD_WEBHOOK_URL` environment variable overrides the file.
3. *(Optional, for Bluesky)* In Bluesky's settings, under Privacy and security → App passwords, make an app password, and add it to `.env` with your handle (or enter both in Settings):
   ```
   BLUESKY_HANDLE=you.bsky.social
   BLUESKY_APP_PASSWORD=1234-abcd-5678-efgh
   ```
   Use an app password, never your account's own one: you can revoke it at any time. This works for accounts hosted by Bluesky itself, not on a self-hosted server.
4. *(Optional, for the album comment)* Add your Anthropic API key to `.env` as `ANTHROPIC_API_KEY=...` (or enter it in Settings). You can also set `MUSICBRAINZ_CONTACT=` to your email or a URL; MusicBrainz asks API clients to identify themselves.
5. *(Optional, to look albums up on Discogs too)* Sign in at [discogs.com](https://www.discogs.com/), open Settings → Developers ([discogs.com/settings/developers](https://www.discogs.com/settings/developers)), click **Generate new token**, and add it to `.env` as `DISCOGS_TOKEN=...` (or enter it in Settings). Treat it like a password: anyone with it can use the API as you.

## Usage

### Windows app

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-gui.txt
.venv\Scripts\pythonw picker_app.pyw
```

Or build `AlbumPicker.exe` (see below) and double-click it.

The first time it runs, the Settings page opens so you can choose your incoming folder ("Music folder"), where to keep the queue file, and whether to post to Discord or Bluesky.

**Up next** shows the current pick with its cover, length and track count, and small covers of your last 10 picks below it. The cover comes from `cover`, `folder`, `albumart` or `front` (`.jpg`, else `.png`) in the album's folder, or from the artwork inside its music files.

- **Random pick:** picks an album and removes it from the queue. **Undo** puts the last pick back.
- **Post to Discord** (or **Bluesky**, or both) posts the pick to each service turned on in Settings, which can also post every pick automatically. With both on, both get the same message, kept to Bluesky's 300 characters; Bluesky shows it as plain text, since it has no bold or italics. If only one of them fails, **Retry** sends the same message to that one. Bluesky posts are public.
- **Replay** (turn it on in Settings): shows an album you've already played, at random from `played.csv`. Every played album has the same chance. It doesn't change the queue or `played.csv`, and you can post it like any other pick.
- **Album comment** (turn it on in Settings): when an album is posted, Album Picker looks it up on [MusicBrainz](https://musicbrainz.org/) and/or [Discogs](https://www.discogs.com/) and has Claude give its take on the album in a sentence or two, quoted under the post. Claude writes from what it knows about the band; the looked-up facts keep it on the right band (lots of bands share a name) and stop it contradicting the record. In Settings you rank the services: the first one that finds the album is used, and the others are fallbacks when it doesn't know the album or is down. Discogs needs a token (see setup). Albums no service knows get a cheeky line about how obscure they are instead. It adds a few seconds to each post and uses your Anthropic API key (Claude Haiku, a fraction of a cent per post).

**History** lists your picks from `played.csv`. Click the star on a row (or press Space on a selected row) to mark an album you want to come back to; **Starred only** shows just those. Right-click a row to post that album.

**Queue** is for choosing the next album yourself. Search by artist, or list the 10 oldest or newest albums, or the 10 smallest or biggest folders, and press **Pick** on one. It's handled like a random pick.

**Refresh library**, at the bottom of the sidebar on every page, finds albums added since the last scan and offers to queue them. It also offers to drop queued albums whose folders are gone. Albums you've already played don't come back. While a scan is running, the button is **Cancel scan**.

**Settings → Library → Find duplicates** looks for albums you have in two folders, even when the folders are named differently. It compares names, track titles, file sizes and playing times, which takes a few minutes on a big library, and lists the pairs in three groups: likely duplicates, ones worth checking, and singles or EPs that are also on a bigger album. Compare the tracks side by side and open either folder in File Explorer. Album Picker never deletes anything: delete the copy you don't want yourself, then use **Check again**, and **Refresh library** to take it off the queue.

Every pick is logged to `played.csv` beside the queue. If you turn down a new album during a refresh, it's logged there as `skipped` so it isn't offered again.

### Command line

```bash
# Scan a library into albums.csv (overwrites it, which refills the queue)
python albumfinder.py "D:\Incoming" albums.csv

# Pick one album, remove it from albums.csv, and post it to Discord
python pick_album.py
```

To try the album comment on its own: `python album_info.py "Chesterfield Kings, the" "2024 - We're Still All The Same"` (add `--facts` to skip the Claude call). Set `ALBUM_INFO = True` in `pick_album.py` to add it to the script's posts, and `POST_TO` to post to Bluesky as well or instead.

`pick_album.py` reads `albums.csv` from the current directory. It removes the pick from the queue only once a post has gone out: if none does, the album stays queued. The script exits with code 1 if any post failed. It doesn't write to `played.csv`, so albums picked this way can be offered again the next time the app refreshes the library.

## Building the .exe

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-gui.txt pyinstaller
.venv\Scripts\python build_exe.py
```

This builds `AlbumPicker.exe` in the project folder. The exe looks for `.env` and `album_picker_config.json` in the folder it runs from, so keep it next to them. It also keeps the small covers of your latest picks there, in a `covers` folder that it cleans up itself.

The exe's version (from `version.py`) shows in its Properties → Details tab.

## Versioning

Album Picker uses [semantic versioning](https://semver.org/), `MAJOR.MINOR.PATCH`, kept in one place: `__version__` in `version.py`. The app shows it in its title bar and in Settings, and `python pick_album.py --version` prints it.

- **PATCH** (0.5.0 → 0.5.1): bug fixes and small tweaks that add nothing new
- **MINOR** (0.5.1 → 0.6.0): new features or settings; PATCH goes back to 0
- **MAJOR** (1.4.2 → 2.0.0): changes that break existing `albums.csv` / `played.csv` / config files, or a major redesign. 1.0.0 is the redesigned Windows app; it still reads the files of earlier versions.

Every commit that changes app code bumps the version, and each new version is tagged `vX.Y.Z`. Two git hooks in `.githooks/` do the checking and tagging; turn them on once per clone:

```bash
git config core.hooksPath .githooks   # pre-commit: refuse code changes without a version bump
git config push.followTags true       # post-commit tags vX.Y.Z; this pushes the tags too
```

Docs-only commits (README, CLAUDE.md, etc.) don't need a bump.

## License

[MIT](LICENSE)
