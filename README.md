# Album Picker

Picks an "album of the day" at random from your folder of downloaded, not-yet-listened-to albums and, if you like, posts it to a Discord channel. Albums are never picked twice: once you've listened to one, you move it into your main library and it's gone from the queue for good.

## The story

If you are like me, you have plundered Bandcamp and perhaps even downloaded some obscure shoegazer EPs from a special source and now have hundreds or perhaps thousands of unlistened albums in your download folder. My download folder got so unweidly that I needed a tool to help me pick what to play next and decided to whip up a pair of python scripts to scan my Download folder for albums and then a second one to randomly pick one from the CSV created by the previous script. Eventually this turned into a launchable Windows exe file to harmonize the scripts into a single GUI, rather than running scripts from a terminal window.

The Discord feature is if you want to spam your music nerd friends in a Discord channel. 

## How it works

Point Album Picker at your downloads (or "incoming") folder, laid out as `<incoming>/<Artist>/<Album>/`. It scans those folders into a queue (`albums.csv`). This does require you to organize your Downloads folder into a structured format. 

Each pick removes that album from the queue for good, and it's never picked again. The idea is that after you've listened to the day's album, you move its folder out of the incoming folder and into your main music library. Album Picker doesn't move anything itself; that step is yours.

The queue only ever holds albums you haven't heard yet. Picks are also logged to `played.csv`, so an album you picked but haven't moved yet still won't come back when you refresh.

## Requirements

- Python 3.10 or later (standard library only; nothing to `pip install`)
- Windows for the GUI and the `.exe`. The command-line scripts run anywhere Python does.
- A Discord webhook URL, if you want picks posted to Discord (optional)
- An Anthropic API key, if you want a short AI comment about each album added to the Discord post (optional)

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
3. *(Optional, for the album comment)* Add your Anthropic API key to `.env` as `ANTHROPIC_API_KEY=...` (or enter it in Settings). You can also set `MUSICBRAINZ_CONTACT=` to your email or a URL; MusicBrainz asks API clients to identify themselves.
4. *(Optional, to look albums up on Discogs too)* Sign in at [discogs.com](https://www.discogs.com/), open Settings → Developers ([discogs.com/settings/developers](https://www.discogs.com/settings/developers)), click **Generate new token**, and add it to `.env` as `DISCOGS_TOKEN=...` (or enter it in Settings). Treat it like a password: anyone with it can use the API as you.

## Usage

### Windows app

```bash
python album_picker_gui.pyw
```

The first time it runs, the Settings window opens so you can choose your incoming folder (the app calls it "Music library folder"), where to keep the queue CSV, and whether to post to Discord.

- **🎲 Random Pick!:** picks an album, removes it from the queue, and posts it to Discord if that's turned on.
- **🔁 Replay** (turn it on in Settings): picks an album you've already played, at random from `played.csv`. Every played album has the same chance. It doesn't change the queue or `played.csv`, and you can post it to Discord like any other pick.
- **🔍 Manual Selection:** choose the next album yourself. "Search for album" searches the queue by artist folder name; the shortlists offer the 10 oldest or newest albums by Date Added, or the 10 smallest or biggest folders. Pick one with Select or a double-click. It's handled like a random pick.
- **🔄 Refresh Library:** finds albums added since the last scan and offers to queue them. It also offers to drop queued albums whose folders are gone. Albums you've already played don't come back.
- **Album comment** (turn it on in Settings): when an album is posted to Discord, Album Picker looks it up on [MusicBrainz](https://musicbrainz.org/) and/or [Discogs](https://www.discogs.com/) and has Claude give its take on the album in a sentence or two, quoted under the post. Claude writes from what it knows about the band; the looked-up facts keep it on the right band (lots of bands share a name) and stop it contradicting the record. In Settings you rank the services: the first one that finds the album is used, and the others are fallbacks when it doesn't know the album or is down. Discogs needs a token (see setup). Albums no service knows get a cheeky line about how obscure they are instead. It adds a few seconds to each post and uses your Anthropic API key (Claude Haiku, a fraction of a cent per post).
- **Recent picks:** your latest picks, read from `played.csv`. Click the ☆ at the end of a row (or press Space on a selected row) to star an album you want to come back to; it turns into ★ and is saved in `played.csv`'s `Starred` column. Click again to unstar. Click the ★ column heading to show only starred picks (the heading becomes [★]); click it again to show them all.

Every pick is logged to `played.csv` beside the queue. If you turn down a new album during a refresh, it's logged there as `skipped` so it isn't offered again.

### Command line

```bash
# Scan a library into albums.csv (overwrites it, which refills the queue)
python albumfinder.py "D:\Incoming" albums.csv

# Pick one album, remove it from albums.csv, and post it to Discord
python pick_album.py
```

To try the album comment on its own: `python album_info.py "Chesterfield Kings, the" "2024 - We're Still All The Same"` (add `--facts` to skip the Claude call). Set `ALBUM_INFO = True` in `pick_album.py` to add it to the script's Discord posts.

`pick_album.py` reads `albums.csv` from the current directory. It removes the pick from the queue only once the Discord post has gone out: if the post fails, the album stays queued and the script exits with code 1. It doesn't write to `played.csv`, so albums picked this way can be offered again the next time the GUI refreshes.

## Building the .exe

```bash
pip install pyinstaller
python build_exe.py
```

This builds `AlbumPicker.exe` in the project folder. The exe looks for `.env` and `album_picker_config.json` in the folder it runs from, so keep it next to them.

The exe's version (from `version.py`) shows in its Properties → Details tab.

## Versioning

Album Picker uses [semantic versioning](https://semver.org/), `MAJOR.MINOR.PATCH`, kept in one place: `__version__` in `version.py`. The GUI shows it in its title bar and in Settings, and `python pick_album.py --version` prints it.

- **PATCH** (0.5.0 → 0.5.1): bug fixes and small tweaks that add nothing new
- **MINOR** (0.5.1 → 0.6.0): new features or settings; PATCH goes back to 0
- **MAJOR** (0.x → 1.0.0): changes that break existing `albums.csv` / `played.csv` / config files. It stays at 0 until the app is considered stable.

Every commit that changes app code bumps the version, and each new version is tagged `vX.Y.Z`. Two git hooks in `.githooks/` do the checking and tagging; turn them on once per clone:

```bash
git config core.hooksPath .githooks   # pre-commit: refuse code changes without a version bump
git config push.followTags true       # post-commit tags vX.Y.Z; this pushes the tags too
```

Docs-only commits (README, CLAUDE.md, etc.) don't need a bump.

## License

[MIT](LICENSE)
