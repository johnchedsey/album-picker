# Album Picker interface rebuild plan

Status: step 1 done in v0.15.9 (`picker_core.py`). Step 2 passed on 2026-12-24: one-file exe 13.6 MB (tkinter one: 12.7 MB), usable in 1.0 to 1.1 s (tkinter window up in about 0.6 s). Steps 3 (Up next page), 4 (History and Queue pages) and 5 (Settings page) built and tested the same day. Step 6 (switch over) done in v1.0.0: the new window is the app and the tkinter one is removed. Written against v0.15.8.

## Goal

Replace the tkinter window with a light, modern one: a sidebar, a large current pick, and a wall of the last 10 covers. Everything the app does today keeps working, and the CSV, config and `.env` formats don't change.

## Decisions

Agreed:

- Light color scheme: off-white background, white controls, soft green accent.
- Sidebar with four pages, combined with large album art.
- The wall shows only the 10 most recent picks. Older small covers are deleted automatically.

Proposed, and accepted by approving this plan:

- Build it as HTML in a `pywebview` window, using the WebView2 runtime already on this PC.
- Relax the "stdlib only" rule for the GUI alone. `pick_album.py`, `albumfinder.py`, `album_info.py` and the other shared files stay stdlib only.
- Drop resizable columns in the pick list. Column widths adapt to the window instead.

Not included: dark mode, new picking features, changes to the command-line scripts.

## Design

**Sidebar:** Up next, History, Queue, Settings, the queue count, and a "Cancel scan" control while a scan runs. A slim status line runs along the bottom of every page.

| Page | Contents |
|---|---|
| Up next | Cover, artist, album, date added, length and tracks, cover pixel size. Random pick, Post to Discord, Undo, and Replay if turned on. Below: "Last 10 picks", a strip of small covers (at most 96 px): ten in one row, or two rows of five in a narrow window. |
| History | Every pick as a text list: selected on, artist, album, length, date added, star. Starred only filter. "Recent picks to show" limits this page only. |
| Queue | Search by artist; oldest, newest, smallest and biggest shortlists; Refresh Library; the queue file link with Open, Open with… and Show in folder. |
| Settings | Four sections: Library (including Rebuild queue), Discord, Album info, Picking (including the Replay switch). |

- The panel behind the current pick takes a pale tint from its cover, kept light enough for dark text.
- Hovering over or tabbing to a wall cover shows its star. Right-click offers "Post to Discord…", as it does in History.
- Cover art comes from `cover.jpg`, `folder.jpg` or `albumart.jpg`, else from the artwork inside the music files (MP3, FLAC, M4A; the first three tracks are tried).
- An album with no cover shows a default picture: the record from the app's icon.
- These stay as pop-ups inside the window: checking the album search before a post, choosing library changes, albums with no audio, and yes/no confirmations.
- Existing keyboard controls stay: Home, End, Page Up, Page Down, and Space to star.

## Small covers

The wall is the 10 latest `played` rows in `played.csv`, leaving out the pick shown at the top. Skipped albums don't count.

- **Where:** a git-ignored `covers` folder beside the config file. Names are a hash of artist, album and pick time, so no folder name ends up in a file name.
- **Saved:** right after a pick is logged, off the UI thread. A failed save never affects the pick.
- **Kept:** at most 12 files: the current pick, the 10 on the wall, and one spare so Undo can bring back the 10th.
- **Deleted:** after each new pick and at startup. Undo deletes the undone pick's image.
- **Safety:** cleanup looks only in `covers`, only at files matching the app's own naming pattern, and never in subfolders. If `played.csv` can't be read, it deletes nothing.
- **First run:** covers for the latest picks are made from the library where the folders still exist. The rest show the default picture.
- **Replay** reads the cover from the library and saves nothing.

Starred albums follow the same rule: the image goes, the star stays.

## Code layout

| File | Role |
|---|---|
| `picker_core.py` (new) | Config, CSVs, scanning, picking and Discord posting, moved from the top of `album_picker_gui.pyw` |
| `covers.py` (new) | Finding, scaling, saving and pruning covers, using the existing Windows GDI+ approach with JPEG output |
| `embeddedart.py` (new) | Reading artwork stored inside music files |
| `picker_app.pyw` (new) | Window, app state, and the functions the page may call |
| `ui/` (new) | `index.html`, `style.css`, `app.js` and local SVG icons. Nothing loads from the internet. |
| `requirements-gui.txt` (new) | Pinned `pywebview` version (6.2.1 is current) |
| `album_picker_gui.pyw` | Stays usable until the new window matches it, then removed |

## Rules the new code must follow

1. **One change at a time.** `pywebview` runs every call from the page in its own thread, unlike tkinter. All queue, history and config changes go through one lock, and a double-click can't make two picks.
2. **Keep the save order.** Log the pick first, then save the queue, and take the log line back out if the queue can't be saved.
3. **Never wait on a dialog while holding the lock.** Today's code pauses mid-function for an answer. Posting, library changes and Undo become two steps: ask, then act on the answer after re-reading the files.
4. **Ignore late results.** Covers, lengths and posts that finish after a newer pick must not change the page, as now.
5. **Treat folder names as plain text.** The page inserts them as text, never HTML, and a content security policy blocks outside scripts.
6. **Keep secrets out of the page.** Settings shows only whether the webhook and keys are set. A new value can be typed in or cleared, but a saved one is never sent back.
7. **Expose little.** The page can call only the named app functions. The window object stays private.

## Steps

Each step is a separate commit and leaves a working app.

### 1. Separate the logic

Move the non-window code to `picker_core.py` and point the current app at it. Behavior doesn't change.

Done when: the current app and its exe work as before, and picks, undo, stars and refresh give identical CSVs on copied data.

### 2. Prove the risky parts

Build a minimal new window with Random pick, a cover and a status message, then package it as a one-file exe.

Done when: the exe opens with its icon, finds `.env` and the config beside it, looks sharp at your display scaling, and its size and startup time are acceptable.

**Stop here and decide.** If packaging is poor, fall back to the custom tkinter theme. Step 1 is still useful either way.

### 3. Up next page

Add the full layout, the 10-cover wall and its cleanup, length, posting with its Retry and Posted states, auto-post, the album search check, Undo and Replay.

### 4. History and Queue pages

Add the list, stars, filter, search, shortlists, Refresh Library, cancelling a scan, and the no-audio list.

### 5. Settings page

Add the four sections, with today's rules for which options are greyed out and what Save refuses. Add Rebuild queue.

### 6. Switch over

- Run the checklist below on the exe.
- Point `build_exe.py` at the new app and include `ui/`.
- Update `README.md` and `CLAUDE.md`, including the relaxed dependency rule.
- Make the pre-commit version check cover `ui/`. It only looks at `.py` and `.pyw` files now.
- Remove the old window.

**Versions:** PATCH bumps through step 5, then 1.0.0 when the new window becomes the app (planned as 0.16.0).

## Checklist before switching

Test in a separate folder with copied CSVs and config and a test webhook, never the live queue.

Passed on 2026-12-24 with a local stand-in for Discord and simulated lookups. Locked files were simulated with read-only ones, not Excel.

- [x] Pick by random (all three modes), search and each shortlist
- [x] Double-click Random pick: only one album leaves the queue
- [x] `played.csv` or `albums.csv` open in Excel: clear error, nothing lost
- [x] Undo restores the queue position, the previous pick, its post state and the 10th cover
- [x] After 15 picks: 10 covers on the wall, no more than 12 files, library `cover.jpg` files untouched
- [x] Unrelated files placed in `covers` survive cleanup
- [x] Covers stay after album folders are moved out of the library
- [x] Post, Retry Post, auto-post, cancelled search check, and no webhook
- [x] Both album info modes, and a lookup service being down
- [x] Refresh with additions, skips and removals; cancelled scan; unplugged drive
- [x] Names containing `&`, `<b>`, quotes, emoji and non-Latin text
- [x] Window size and maximized state are remembered
- [x] Existing config and older `played.csv` files load correctly
- [x] `pick_album.py` still works on the same queue

## Main risks

| Risk | Response |
|---|---|
| The one-file exe is large, slow or fails to start | Tested in step 2, before most of the work |
| Posting, Undo or scanning changes subtly when untangled from the window | Logic moves first; old and new compared on copied data |
| WebView2 is missing on another PC | Plain Windows message explaining what to install |
| A `pywebview` update breaks something | Version pinned |
