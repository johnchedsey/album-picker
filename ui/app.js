"use strict";
// Folder names, comments and errors come from outside: always insert them with textContent, never as HTML.
const $ = id => document.getElementById(id);
const api = () => window.pywebview.api;
let view = { seq: 0 };
let shownId = null; // the album whose cover and length are on the page
const NO_COVER = "no-cover.svg"; // drawn like the app's icon
const smallCovers = new Map(); // pick id -> image URL, or "" while loading

function make(tag, props = {}, ...children) {
  const element = Object.assign(document.createElement(tag), props);
  element.append(...children);
  return element;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

// --- Dialogs: ask() resolves to the clicked button's value, or null for Cancel or Escape ---

let lastQuestion = Promise.resolve();

/** One question at a time: a second waits for the first to be answered. */
function ask(...question) {
  const answer = lastQuestion.then(() => openDialog(...question));
  lastQuestion = answer.catch(() => {});
  return answer;
}

function openDialog(title, body, buttons, wide = false) {
  const dialog = $("dialog");
  dialog.className = wide ? "wide" : "";
  $("dialog-title").textContent = title;
  $("dialog-body").replaceChildren(...body);
  $("dialog-buttons").replaceChildren(...buttons.map(([label, value, primary]) => {
    const button = make("button", { type: primary ? "submit" : "button", textContent: label, className: primary ? "primary" : "" });
    button.addEventListener("click", event => {
      event.preventDefault();
      dialog.answer = value;
      dialog.close();
    });
    return button;
  }));
  return new Promise(resolve => {
    dialog.answer = null;
    dialog.addEventListener("close", () => resolve(dialog.answer), { once: true });
    dialog.showModal();
    (dialog.querySelector(".field input") || dialog.querySelector(".primary")).focus();
    dialog.querySelector(".field input")?.select();
  });
}

async function askLookup({ folder, artist, album, mode, sources }) {
  const artistBox = make("input", { value: artist });
  const albumBox = make("input", { value: album });
  artistBox.addEventListener("input", () => {
    $("dialog-buttons").querySelector(".primary").disabled = !artistBox.value.trim(); // always needed
  });
  const what = mode === "comment" ? "the AI comment" : "its release year and genres";
  const choice = await ask("Look up album info", [
    make("p", { textContent: `Before posting, the album is looked up on ${sources} for ${what}. Check the search terms, or fix them if the folder name fooled the cleanup.` }),
    make("p", { className: "meta", textContent: `Folder: ${folder[0]}\n${folder[1]}` }),
    make("label", { className: "field" }, "Artist", artistBox),
    make("label", { className: "field" }, "Album", albumBox),
    make("p", { className: "meta", textContent: "Leave Album empty to look up the artist only." }),
  ], [["Cancel", null], [mode === "comment" ? "Post without comment" : "Post without album info", "skip"], ["Search", "search", true]]);
  return choice === "search" ? { terms: [artistBox.value, albumBox.value], skip: false }
    : choice === "skip" ? { terms: null, skip: true } : null;
}

// --- Drawing the page from a view (picker_app.pyw's Api._view) ---

function showProgress(text) {
  $("status").textContent = text;
}

function render(next) {
  if (next.seq <= view.seq) return; // an older answer that arrived late
  view = next;
  const card = view.card;
  $("status").textContent = view.status;
  $("queued").textContent = view.queued;
  $("artist").textContent = card ? card.artist : "What’s next?";
  $("album").textContent = card ? card.album : "Press Random pick to choose an album";
  $("dates").textContent = card ? card.dates : "";
  $("undo").disabled = !view.undo;
  $("replay").hidden = !view.replay;
  $("post").hidden = !(card && card.post.show);
  if (card) {
    $("post-label").textContent = card.post.label;
    $("post").disabled = !card.post.enabled;
    $("spinner").hidden = !card.post.busy;
  }
  if ((card ? card.id : null) !== shownId) showAlbum(card);
  renderWall();
  $("queue-file").textContent = view.queue_file;
  $("scan").textContent = view.scanning ? "Cancel scan" : "Refresh library";
  $("last-duplicates").hidden = !view.duplicates_kept;
  $("last-duplicates").textContent = `Last results (${view.duplicates_kept})`;
}

function showAlbum(card) {
  shownId = card ? card.id : null;
  const image = $("cover");
  image.hidden = Boolean(card); // blank while the cover loads
  image.src = NO_COVER;
  $("length").textContent = $("size").textContent = "";
  $("hero").style.backgroundColor = "";
  if (!card) return;
  const current = () => shownId === card.id;
  $("length").textContent = "Length: …";
  api().length(card.id).then(text => { if (current()) $("length").textContent = text; })
    .catch(() => { if (current()) $("length").textContent = ""; });
  api().cover(card.id).then(async cover => {
    if (!current()) return;
    if (!cover.src) { image.hidden = false; return; }
    image.src = cover.src;
    await image.decode();
    if (!current()) return;
    image.hidden = false;
    $("size").textContent = `Cover ${cover.size}`;
    $("hero").style.backgroundColor = paleTint(image);
  }).catch(() => {
    if (!current()) return;
    image.src = NO_COVER;
    image.hidden = false;
  });
}

/** The cover's main color, made pale enough for dark text. */
function paleTint(image) {
  const canvas = make("canvas", { width: 24, height: 24 });
  const context = canvas.getContext("2d");
  context.drawImage(image, 0, 0, 24, 24);
  const { data } = context.getImageData(0, 0, 24, 24);
  let x = 0, y = 0, total = 0;
  for (let i = 0; i < data.length; i += 4) {
    const [r, g, b] = [data[i] / 255, data[i + 1] / 255, data[i + 2] / 255];
    const chroma = Math.max(r, g, b) - Math.min(r, g, b); // vivid pixels decide the hue
    const hue = Math.atan2(Math.sqrt(3) * (g - b), 2 * r - g - b);
    x += chroma * chroma * Math.cos(hue);
    y += chroma * chroma * Math.sin(hue);
    total += chroma;
  }
  const saturation = Math.min(45, Math.round(total / (data.length / 4) * 200));
  const degrees = Math.round(Math.atan2(y, x) * 180 / Math.PI + 360) % 360;
  return `hsl(${degrees} ${saturation}% 93%)`;
}

function renderWall() {
  const picks = view.wall;
  $("recent").hidden = !picks.length;
  const ids = new Set(picks.map(pick => pick.id));
  for (const id of smallCovers.keys()) if (!ids.has(id)) smallCovers.delete(id);
  const focused = document.activeElement?.closest?.(".tile")?.dataset.id;
  $("wall").replaceChildren(...picks.map(tile));
  if (focused) [...$("wall").children].find(t => t.dataset.id === focused)?.querySelector(".star").focus();
  fitWall();
}

/** Shows the names under the wall in full, and shortens them only if the page would have to scroll. */
function fitWall() {
  const page = $("page-next");
  $("wall").classList.remove("tight");
  $("wall").classList.toggle("tight", page.scrollHeight > page.clientHeight);
}
const wallFit = new ResizeObserver(fitWall); // the window, or the pick above, changed size
wallFit.observe($("page-next"));
wallFit.observe($("hero"));

function tile(pick) {
  const star = make("button", { className: "star", title: pick.starred ? "Remove star" : "Star" }, icon("star"));
  star.setAttribute("aria-label", `Star ${pick.artist}, ${pick.album}`);
  star.setAttribute("aria-pressed", pick.starred);
  star.addEventListener("click", () => call(() => api().star(pick.id, !pick.starred)));
  const art = make("div", { className: "art" }, star);
  const element = make("div", { className: "tile", title: `${pick.artist}\n${pick.album}\nPicked ${pick.picked}` },
    art, make("p", { textContent: pick.artist }), make("p", { className: "meta", textContent: pick.album }));
  element.dataset.id = pick.id;
  element.addEventListener("contextmenu", event => openMenu(event, star, postItem(pick)));
  if (smallCovers.get(pick.id)) addSmallCover(element, smallCovers.get(pick.id));
  else if (!smallCovers.has(pick.id)) {
    smallCovers.set(pick.id, "");
    api().wall_cover(pick.id).then(({ src }) => {
      if (!smallCovers.has(pick.id)) return;
      src = src || NO_COVER;
      smallCovers.set(pick.id, src);
      const now = [...$("wall").children].find(t => t.dataset.id === pick.id); // may have been redrawn
      if (now) addSmallCover(now, src);
    }).catch(() => smallCovers.delete(pick.id));
  }
  return element;
}

function addSmallCover(element, src) {
  if (!element.querySelector("img")) element.querySelector(".star").before(make("img", { src, alt: "" }));
}

// --- Actions ---

/** Run an Api call that returns a view, show it, then any error or automatic post that came with it. */
async function call(action) {
  try {
    const next = await action();
    render(next);
    if (next.error) await ask(next.error.title, [make("p", { textContent: next.error.text })], [["OK", null, true]]);
    else {
      if (next.picked) showPage("next");
      if (next.auto_post) await post(next.card.id);
      if (next.notice) await ask(next.notice.title, [make("p", { textContent: next.notice.text })], [["OK", null, true]]);
      if (next.duplicates) await reviewDuplicates(next.duplicates);
      else if (next.changes) await reviewScan(next);
      else if (next.no_audio && next.no_audio.length) await reviewNoAudio(next.no_audio);
    }
  } catch (error) {
    showProgress(`Something went wrong: ${error.message || error}`);
  }
}

/** listed: chosen from the wall or History rather than with the Post button. */
async function post(id, listed = false) {
  const question = await api().ask_post(id, listed);
  let choice = { terms: null, skip: false };
  if (question.lookup) choice = await askLookup(question.lookup);
  else if (question.confirm && !await ask(`Post to ${question.to}`, [make("p", { textContent: `Post ${question.confirm} to ${question.to}?` })],
    [["Cancel", null], ["Post", true, true]])) return;
  await call(() => choice ? api().post(id, choice.terms, choice.skip, listed) : api().cancel_post(id));
}

async function newAlbum(action) {
  $("pick").disabled = $("replay").disabled = true;
  try {
    const next = action();
    await next.catch(() => {});
    $("pick").disabled = $("replay").disabled = false; // before call(), which waits for an automatic post
    await call(() => next);
  } finally {
    $("pick").disabled = $("replay").disabled = false;
  }
}

async function undo() {
  const last = view.undo;
  if (!last) return;
  const yes = await ask("Undo pick", [make("p", { textContent: `Put ${last.name} back in the queue?` })],
    [["Cancel", null], ["Put it back", true, true]]);
  if (yes) await call(() => api().undo(last.id));
}

const postItem = pick => [view.post_to ? `Post to ${view.post_to}…` : "Post…", () => post(pick.id, true).catch(failed), Boolean(view.post_to)];

/** A right-click menu at the pointer, or below anchor when it was opened from the keyboard. */
function openMenu(event, anchor, ...items) {
  event.preventDefault();
  const menu = $("menu");
  menu.replaceChildren(...items.map(([label, action, enabled = true]) => {
    const item = make("button", { textContent: label, disabled: !enabled });
    item.setAttribute("role", "menuitem");
    item.addEventListener("click", () => { closeMenu(); action(); });
    return item;
  }));
  menu.hidden = false;
  const box = anchor.getBoundingClientRect();
  const [x, y] = event.clientX || event.clientY ? [event.clientX, event.clientY] : [box.left, box.bottom];
  menu.style.left = `${Math.min(x, innerWidth - menu.offsetWidth - 4)}px`;
  menu.style.top = `${Math.min(y, innerHeight - menu.offsetHeight - 4)}px`;
  menu.querySelector("button").focus();
}

const closeMenu = () => { $("menu").hidden = true; };
document.addEventListener("pointerdown", event => { if (!$("menu").contains(event.target)) closeMenu(); });
document.addEventListener("keydown", event => { if (event.key === "Escape") closeMenu(); });
document.addEventListener("contextmenu", event => { if (event.target.tagName !== "INPUT") event.preventDefault(); });
window.addEventListener("blur", closeMenu);
const failed = error => showProgress(`Something went wrong: ${error.message || error}`);
$("pick").addEventListener("click", () => newAlbum(() => api().pick()));
$("replay").addEventListener("click", () => newAlbum(() => api().replay()));
$("post").addEventListener("click", () => post(view.card.id).catch(failed));
$("undo").addEventListener("click", undo);

// --- Pages ---

function showPage(name) {
  for (const button of document.querySelectorAll(".page[data-page]")) {
    const current = button.dataset.page === name;
    $(`page-${button.dataset.page}`).hidden = !current;
    if (current) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (name === "history") loadHistory(() => api().history());
  if (name === "queue") {
    clearResults(); // the queue may have changed since
    $("search").focus();
  }
  if (name === "settings") loadSettings().catch(failed);
}

/** The sidebar's way to a page: asks first if Settings has unsaved changes. */
async function goTo(name) {
  if (!$("page-settings").hidden) {
    if (name === "settings") return;
    if (settingsChanged()) {
      const answer = await ask("Unsaved changes", [make("p", { textContent: "Save the changes you made in Settings?" })],
        [["Cancel", null], ["Discard", "discard"], ["Save", "save", true]]);
      if (!answer || (answer === "save" && !await saveSettings())) return;
    }
  }
  showPage(name);
}

for (const button of document.querySelectorAll(".page[data-page]")) button.addEventListener("click", () => goTo(button.dataset.page).catch(failed));

function cell(text, className = "") {
  return make("td", { textContent: text, title: text, className });
}

// --- History page ---

const historyRows = () => [...$("history").tBodies[0].rows];
let historyRequest = 0;

async function loadHistory(action) {
  const request = ++historyRequest;
  try {
    const { rows, total, starred_only, error } = await action();
    if (request !== historyRequest) return;
    $("starred-only").setAttribute("aria-pressed", starred_only);
    $("history").tBodies[0].replaceChildren(...rows.map(historyRow));
    $("history").hidden = !rows.length;
    $("history-empty").hidden = Boolean(rows.length);
    $("history-empty").textContent = error || (starred_only ? "No starred picks yet. Click the star on a pick to add it here."
      : "Nothing has been picked yet.");
    const kind = starred_only ? "starred picks" : "picks";
    $("history-count").textContent = error ? "" : rows.length < total
      ? `Latest ${rows.length.toLocaleString()} of ${total.toLocaleString()} ${kind}` : `${total.toLocaleString()} ${kind}`;
    if (rows.length) historyRows()[0].tabIndex = 0;
  } catch (error) {
    failed(error);
  }
}

function historyRow(pick) {
  const star = make("button", { className: "star", tabIndex: -1 }, icon("star"));
  const row = make("tr", { tabIndex: -1 }, cell(pick.picked, "dim"), cell(pick.artist), cell(pick.album),
    cell(pick.length, "num"), cell(pick.added, "dim"), make("td", {}, star));
  const drawStar = () => {
    star.title = pick.starred ? "Remove star" : "Star";
    star.setAttribute("aria-label", `Star ${pick.artist}, ${pick.album}`);
    star.setAttribute("aria-pressed", pick.starred);
  };
  // With "Starred only" on, an unstarred row stays until the page is next opened, so a misclick is easy to undo.
  row.toggleStar = () => call(async () => {
    const next = await api().star(pick.id, !pick.starred);
    if (!next.error) pick.starred = !pick.starred;
    drawStar();
    return next;
  });
  drawStar();
  star.addEventListener("click", row.toggleStar);
  row.addEventListener("click", () => selectRow(row));
  row.addEventListener("contextmenu", event => { selectRow(row); openMenu(event, row, postItem(pick)); });
  return row;
}

function selectRow(row) {
  for (const other of historyRows()) {
    if (other === row) other.setAttribute("aria-selected", "true");
    else other.removeAttribute("aria-selected");
    other.tabIndex = other === row ? 0 : -1;
  }
  row.focus({ preventScroll: true });
  // Not scrollIntoView(): the heading stays on top of the first row it scrolls to.
  const page = $("page-history").getBoundingClientRect(), box = row.getBoundingClientRect();
  const top = page.top + $("history").tHead.offsetHeight;
  if (box.top < top) $("page-history").scrollTop -= top - box.top;
  else if (box.bottom > page.bottom) $("page-history").scrollTop += box.bottom - page.bottom;
}

$("history").addEventListener("keydown", event => {
  const rows = historyRows();
  const at = rows.indexOf(document.activeElement);
  if (at < 0) return;
  if (event.key === " ") {
    event.preventDefault();
    rows[at].toggleStar();
    return;
  }
  const page = Math.max(1, Math.floor($("page-history").clientHeight / rows[at].offsetHeight) - 2);
  const to = { ArrowDown: at + 1, ArrowUp: at - 1, PageDown: at + page, PageUp: at - page, Home: 0, End: rows.length - 1 }[event.key];
  if (to === undefined) return;
  event.preventDefault();
  selectRow(rows[Math.max(0, Math.min(rows.length - 1, to))]);
});
$("starred-only").addEventListener("click", () =>
  loadHistory(() => api().show_starred_only($("starred-only").getAttribute("aria-pressed") !== "true")));

// --- Queue page ---

const lists = [...document.querySelectorAll("[data-list]")];
let resultsRequest = 0;

function clearResults(text = "Type at least 3 letters of an artist's name, or choose a list.") {
  resultsRequest++;
  $("search").value = "";
  pressList(null);
  showResults([], text);
}

function pressList(pressed) {
  for (const button of lists) button.setAttribute("aria-pressed", button === pressed);
}

function showResults(rows, text) {
  const sized = rows.some(row => row.size);
  $("found").textContent = text;
  $("results").hidden = !rows.length;
  $("size-head").hidden = !sized;
  $("results").tBodies[0].replaceChildren(...rows.map(({ artist, album, added, size }) => {
    const choose = () => newAlbum(() => api().pick_album(artist, album));
    const button = make("button", { className: "pick-one", textContent: "Pick" });
    button.setAttribute("aria-label", `Pick ${artist}, ${album}`);
    button.addEventListener("click", choose);
    const row = make("tr", {}, cell(artist), cell(album), cell(added, "dim"));
    if (sized) row.append(cell(size, "num"));
    row.append(make("td", {}, button));
    row.addEventListener("dblclick", event => { if (event.target !== button) choose(); });
    return row;
  }));
}

/** Search as you type from 3 letters; Enter also searches for shorter names. */
async function search(anyLength) {
  const text = $("search").value.trim();
  if (!text || (text.length < 3 && !anyLength)) {
    resultsRequest++;
    pressList(null);
    showResults([], "Type at least 3 letters of an artist's name, or choose a list.");
    return;
  }
  const request = ++resultsRequest;
  pressList(null);
  const { rows, total, error } = await api().search(text);
  if (request !== resultsRequest) return;
  showResults(rows, error || (!total ? `No artist in the queue matches “${text}”.`
    : `${total.toLocaleString()} album${total === 1 ? "" : "s"} found${rows.length < total ? `, showing the first ${rows.length}` : ""}.`));
}

async function shortlist(button) {
  const kind = button.dataset.list;
  const measured = kind === "smallest" || kind === "biggest";
  clearResults(measured ? "Measuring the album folders. This can take a while…" : "");
  const request = resultsRequest;
  pressList(button);
  const slow = lists.filter(other => ["smallest", "biggest"].includes(other.dataset.list));
  if (measured) for (const other of slow) other.disabled = true; // one measurement at a time
  try {
    const { rows, error } = await api().shortlist(kind);
    if (request !== resultsRequest) return;
    showResults(rows, error || (rows.length ? "" : "The queue is empty."));
  } finally {
    if (measured) for (const other of slow) other.disabled = false;
  }
}

$("search").addEventListener("input", () => search(false).catch(failed));
$("search").addEventListener("keydown", event => { if (event.key === "Enter") search(true).catch(failed); });
for (const button of lists) button.addEventListener("click", () => shortlist(button).catch(failed));
$("queue-file").addEventListener("click", () => call(() => api().open_queue("open")));
$("queue-file").addEventListener("contextmenu", event => openMenu(event, $("queue-file"),
  ["Open", () => call(() => api().open_queue("open"))],
  ["Open with…", () => call(() => api().open_queue("choose"))],
  ["Show in folder", () => call(() => api().open_queue("folder"))]));

// --- Refresh Library ---

/** The sidebar's one button for scans: cancels the one that is running, whatever started it. */
async function refreshOrCancel(event) {
  if (event.detail > 1) return; // a double-click must not cancel the scan its first click started
  if (view.scanning) return call(() => api().cancel_scan());
  // Only while Settings is open: changes that were discarded stay in its boxes and must not be saved.
  if (!$("page-settings").hidden && !await readyToScan("Refresh Library")) return;
  await call(() => api().refresh_library());
}
$("scan").addEventListener("click", event => refreshOrCancel(event).catch(failed));

async function reviewScan({ changes, no_audio }) {
  if (changes.new.length || changes.missing.length) await reviewChanges(changes);
  else await ask("Refresh Library", [make("p", { textContent: "The queue is already in sync with the library." })], [["OK", null, true]]);
  if (no_audio.length) await reviewNoAudio(no_audio);
}

async function reviewChanges({ scan, new: added, missing }) {
  const body = [];
  const group = (title, help, albums, note) => {
    const boxes = albums.map(() => make("input", { type: "checkbox", checked: true }));
    const setAll = on => { for (const box of boxes) box.checked = on; };
    const link = (label, on) => {
      const button = make("button", { type: "button", className: "link", textContent: label });
      button.addEventListener("click", () => setAll(on));
      return button;
    };
    body.push(make("section", { className: "group" }, make("h3", { textContent: `${title} (${albums.length.toLocaleString()})` }),
      make("p", { className: "meta", textContent: help }),
      make("div", { className: "links" }, link("Select all", true), link("Select none", false)),
      make("div", { className: "checks" }, ...albums.map((album, i) => make("label", {}, boxes[i],
        make("span", { className: "name", textContent: `${album.artist} — ${album.album}` }),
        make("span", { className: "meta", textContent: note(album) }))))));
    return boxes;
  };
  const ticked = boxes => boxes.flatMap((box, i) => box.checked ? [i] : []);
  const add = added.length ? group("New albums", "Ticked albums are added to the queue. Unticked ones are remembered as already heard, so they won't show up again.", added, album => `added ${album.added}`) : [];
  const remove = missing.length ? group("Deleted from the library", "These queued albums are no longer in the library folder. Ticked ones are removed from the queue.", missing, () => "") : [];
  if (await ask("Library changes", body, [["Cancel", null], ["Apply changes", true, true]], true)) {
    await call(() => api().apply_changes(scan, ticked(add), ticked(remove)));
  }
}

async function reviewNoAudio(albums) {
  const message = make("p");
  const list = make("div", { className: "checks" });
  const again = make("button", { type: "button", textContent: "Check again" });
  const fill = left => {
    message.textContent = left.length
      ? `${left.length} album folder(s) contain no audio files. Open a folder to check it and delete it yourself, then click Check again. Refresh Library removes deleted folders from the queue.`
      : "Every album folder contains audio files.";
    list.hidden = !left.length;
    list.replaceChildren(...left.map(({ artist, album, note }) => {
      const open = make("button", { type: "button", textContent: "Open folder" });
      open.addEventListener("click", async () => {
        const problem = await api().open_no_audio(artist, album);
        if (problem) message.textContent = problem;
      });
      return make("div", {}, make("span", { className: "name", textContent: `${artist} — ${album}` }),
        make("span", { className: "meta", textContent: note }), open);
    }));
  };
  again.addEventListener("click", async () => {
    again.disabled = true;
    try { fill(await api().check_no_audio()); } finally { again.disabled = false; }
  });
  fill(albums);
  await ask("Album folders with no audio", [message, make("section", { className: "group" }, list), make("p", { className: "meta" }, again)],
    [["Close", null, true]], true);
}

// --- Duplicates ---

const DUPLICATE_GROUPS = [
  ["Likely duplicates", "The same music in two folders.", ["exact", "same"]],
  ["Worth checking", "Alike, but not clearly the same recording.", ["maybe"]],
  ["Included in a bigger album", "Such as a single or EP that is also on a collection. You may want to keep both.", ["part"]],
];

async function reviewDuplicates(found) {
  const message = make("p");
  const list = make("div", { className: "pairs" });
  const again = make("button", { type: "button", textContent: "Check again" });
  const fill = pairs => {
    message.textContent = pairs.length
      ? "Nothing is deleted for you. Open the folders to compare them and delete the one you don't want, then click Check again. Refresh library removes deleted folders from the queue."
      : "No duplicate albums found.";
    list.hidden = again.hidden = !pairs.length;
    list.replaceChildren(...DUPLICATE_GROUPS.flatMap(([title, help, kinds]) => {
      const group = pairs.filter(pair => kinds.includes(pair.kind));
      return group.length ? [make("section", { className: "group" }, make("h3", { textContent: `${title} (${group.length})` }),
        make("p", { className: "meta", textContent: help }), ...group.map(duplicatePair))] : [];
    }));
  };
  const duplicatePair = ({ why, albums }) => {
    const tracks = make("details", {}, make("summary", { textContent: "Compare tracks" }),
      make("div", { className: "sides" }, ...albums.map(album => make("ol", {}, ...album.tracks.map(({ name, length }) =>
        make("li", {}, make("span", { className: "name", textContent: name }), make("span", { textContent: length })))))));
    return make("article", { className: "pair" }, make("p", { textContent: why }),
      make("div", { className: "sides" }, ...albums.map(({ artist, album, about }) => {
        const open = make("button", { type: "button", textContent: "Open folder" });
        open.setAttribute("aria-label", `Open folder: ${artist}, ${album}`);
        open.addEventListener("click", async () => {
          const problem = await api().open_duplicate(artist, album);
          if (problem) message.textContent = problem;
        });
        return make("div", {}, make("p", { textContent: artist }), make("p", { className: "name", textContent: album }),
          make("p", { className: "meta", textContent: about }), open);
      })), tracks);
  };
  again.addEventListener("click", async () => {
    again.disabled = true;
    message.textContent = "Checking the folders again…";
    try {
      const left = await api().check_duplicates();
      fill(left);
      view.duplicates_kept = left.length;
      $("last-duplicates").hidden = !left.length;
      $("last-duplicates").textContent = `Last results (${left.length})`;
    } catch (error) {
      message.textContent = `Something went wrong: ${error.message || error}`;
    } finally { again.disabled = false; }
  });
  fill(found);
  await ask("Duplicate albums", [message, list, make("p", { className: "meta" }, again)], [["Close", null, true]], true);
}

// --- Settings page: picker_app.pyw's save_settings() applies the same rules again when saving ---

const settingsPage = $("page-settings");
const setting = key => settingsPage.querySelector(`[data-setting="${key}"]`);
const secretBox = key => settingsPage.querySelector(`[data-secret="${key}"]`);
const radios = name => [...settingsPage.querySelectorAll(`[name="${name}"]`)];
const chosen = name => (radios(name).find(radio => radio.checked) || {}).value;
const choose = (name, value) => { for (const radio of radios(name)) radio.checked = radio.value === value; };
const boxes = id => [...$(id).querySelectorAll("input")];
let savedSecrets = {}; // key -> whether one is saved; the secrets themselves never reach the page
let removedSecrets = new Set();
let settingsBefore = ""; // the page's values as loaded, to tell whether anything was changed
let settingsRequest = 0;

const hasSecret = key => Boolean(secretBox(key).value.trim()) || (savedSecrets[key] && !removedSecrets.has(key));

async function loadSettings() {
  const request = ++settingsRequest;
  const values = await api().settings();
  if (request !== settingsRequest) return;
  savedSecrets = values.saved;
  removedSecrets = new Set();
  for (const box of settingsPage.querySelectorAll("[data-secret]")) box.value = "";
  for (const box of settingsPage.querySelectorAll("[data-setting]")) {
    if (box.type === "checkbox") box.checked = values[box.dataset.setting];
    else box.value = values[box.dataset.setting];
  }
  choose("album_info_mode", values.album_info_mode);
  choose("pick_mode", values.pick_mode);
  $("weight-count").checked = values.artist_weight === "count";
  $("weight-sqrt").checked = values.artist_weight === "sqrt";
  $("sources").replaceChildren(...values.services.map(service => sourceRow(service, !values.lookup_off.includes(service.id))));
  $("personas").replaceChildren(...values.personas.map(({ id, name }) => make("label", { className: "opt" },
    make("input", { type: "checkbox", value: id, checked: !values.personas_off.includes(id) }), name)));
  $("version").textContent = `v${values.version}`;
  updateSettings();
  settingsBefore = JSON.stringify(readSettings());
  updateSettings();
}

function sourceRow({ id, name, needs_token }, on) {
  const box = make("input", { type: "checkbox", value: id, checked: on });
  const mover = (label, step) => {
    const button = make("button", { type: "button", textContent: step < 0 ? "▲" : "▼", title: label });
    button.setAttribute("aria-label", `${label}: ${name}`);
    button.addEventListener("click", () => {
      if (step < 0) row.previousElementSibling.before(row);
      else row.nextElementSibling.after(row);
      updateSettings();
      (button.disabled ? row.querySelector("button:enabled") : button).focus();
    });
    return button;
  };
  const row = make("div", {}, make("label", { className: "opt" }, box, name), mover("Move up", -1), mover("Move down", 1),
    make("span", { className: "meta", textContent: needs_token ? "Needs a Discogs token (below)" : "" }));
  row.needsToken = needs_token;
  return row;
}

function readSettings() {
  const values = { album_info_mode: chosen("album_info_mode"), pick_mode: chosen("pick_mode"),
    artist_weight: $("weight-count").checked ? "count" : $("weight-sqrt").checked ? "sqrt" : "equal",
    lookup_order: boxes("sources").map(box => box.value),
    lookup_off: boxes("sources").filter(box => !box.checked).map(box => box.value),
    personas_off: boxes("personas").filter(box => !box.checked).map(box => box.value) };
  for (const box of settingsPage.querySelectorAll("[data-setting]")) {
    values[box.dataset.setting] = box.type === "checkbox" ? box.checked : box.value;
  }
  for (const box of settingsPage.querySelectorAll("[data-secret]")) { // null keeps the saved one
    values[box.dataset.secret] = box.value.trim() || (removedSecrets.has(box.dataset.secret) ? "" : null);
  }
  return values;
}

const settingsChanged = () => settingsBefore !== "" && JSON.stringify(readSettings()) !== settingsBefore;

/** Grey out what doesn't apply, and untick what can't be on. */
function updateSettings() {
  const discord = hasSecret("webhook_url"), bluesky = Boolean(setting("bluesky_handle").value.trim()) && hasSecret("bluesky_app_password");
  setting("discord_on").disabled = !discord; // without them the ticks stay, for when they are added
  setting("bluesky_on").disabled = !bluesky;
  $("discord-needs").hidden = discord;
  $("bluesky-needs").hidden = bluesky;
  const posting = (discord && setting("discord_on").checked) || (bluesky && setting("bluesky_on").checked);
  const apiKey = hasSecret("anthropic_api_key"), token = hasSecret("discogs_token");
  if (!discord && !bluesky) for (const key of ["post_to_discord", "auto_post", "album_info"]) setting(key).checked = false;
  if (setting("auto_post").checked) setting("post_to_discord").checked = false; // the button only shows after a failed post
  setting("auto_post").disabled = setting("album_info").disabled = !posting;
  setting("post_to_discord").disabled = !posting || setting("auto_post").checked;

  if (!apiKey && chosen("album_info_mode") === "comment") choose("album_info_mode", "genres");
  const info = posting && setting("album_info").checked, comment = chosen("album_info_mode") === "comment";
  for (const radio of radios("album_info_mode")) radio.disabled = !info || (radio.value === "comment" && !apiKey);
  setting("confirm_lookup").disabled = !info;
  $("sources-title").textContent = comment ? "Look albums up on, in this order (the first that finds it is used)"
    : "Look albums up on (all that are ticked, combined in this order)";
  $("sources-title").className = info ? "" : "off";
  [...$("sources").children].forEach((row, i, all) => {
    const usable = !row.needsToken || token; // without its token it keeps its tick, for when one is added
    const [up, down] = row.querySelectorAll("button");
    row.querySelector("input").disabled = !info || !usable;
    up.disabled = !info || i === 0;
    down.disabled = !info || i === all.length - 1;
    row.querySelector(".meta").hidden = usable;
  });
  $("personas-title").className = info && comment ? "" : "off";
  for (const box of boxes("personas")) box.disabled = !(info && comment);

  const byArtist = chosen("pick_mode") !== "album", strong = $("weight-count"), gentle = $("weight-sqrt");
  strong.disabled = !byArtist || gentle.checked;
  gentle.disabled = !byArtist || strong.checked;
  setting("artist_favor_wait").disabled = !byArtist;
  $("artist-note").textContent = byArtist ? "With nothing ticked, every artist has the same chance." : "These only apply when picking a random artist.";
  $("weight-note").hidden = !(byArtist && (strong.checked || gentle.checked));
  setting("artist_skip_count").disabled = !setting("artist_skip_recent").checked;

  $("s-log").value = setting("csv_path").value.trim() && setting("csv_path").value.trim().replace(/[^\\/]*$/, "played.csv");
  $("show-log").disabled = !$("s-log").value;
  for (const box of settingsPage.querySelectorAll("[data-secret]")) {
    const key = box.dataset.secret, removed = removedSecrets.has(key);
    const remove = settingsPage.querySelector(`[data-remove="${key}"]`);
    box.placeholder = !savedSecrets[key] ? "Not set" : removed ? "Will be removed when you save" : "Saved (type to replace it)";
    remove.hidden = !savedSecrets[key];
    remove.textContent = removed ? "Keep" : "Remove";
  }
  const changed = settingsChanged();
  $("save").disabled = $("discard").disabled = !changed;
  $("unsaved").textContent = changed ? "You have unsaved changes" : "";
}

/** Returns whether the settings were saved; if not, the reason has been shown. */
async function saveSettings() {
  let saved = false;
  await call(async () => {
    const next = await api().save_settings(readSettings());
    saved = !next.error;
    return next;
  });
  if (saved) await loadSettings();
  return saved;
}

async function browse(what, key) {
  const path = await api().browse(what, setting(key).value.trim());
  if (!path) return;
  setting(key).value = path;
  updateSettings();
}

/** Saves the settings first, like the old window did, so the scan is of the folder shown on the page. */
async function readyToScan(title) {
  if (settingsChanged() && !await saveSettings()) return false;
  if (!view.scanning) return true;
  await ask(title, [make("p", { textContent: "A library scan is already running. Cancel it or wait for it to finish." })], [["OK", null, true]]);
  return false;
}

async function rebuildQueue() {
  if (!await readyToScan("Rebuild queue")) return;
  const yes = await ask("Rebuild queue", [make("p", { textContent: `Rescan all of ${setting("library_dir").value} and write a new ${view.queue_file} listing every album found?` }),
    make("p", { className: "meta", textContent: "The current queue is replaced, so albums you've already played come back. The picks log is not changed." })],
    [["Cancel", null], ["Rebuild queue", true, true]]);
  if (yes) await call(() => api().rebuild_queue());
}

settingsPage.addEventListener("input", updateSettings);
// Turning automatic posting off brings the button back.
setting("auto_post").addEventListener("change", event => {
  if (!event.target.checked) setting("post_to_discord").checked = true;
  updateSettings();
});
for (const button of settingsPage.querySelectorAll("[data-remove]")) button.addEventListener("click", () => {
  const key = button.dataset.remove;
  if (!removedSecrets.delete(key)) removedSecrets.add(key);
  secretBox(key).value = "";
  updateSettings();
});
$("browse-library").addEventListener("click", () => browse("library", "library_dir").catch(failed));
$("browse-csv").addEventListener("click", () => browse("queue", "csv_path").catch(failed));
$("show-log").addEventListener("click", () => call(() => api().show_history(setting("csv_path").value.trim())));
$("rebuild").addEventListener("click", () => rebuildQueue().catch(failed));
$("find-duplicates").addEventListener("click", async () => {
  if (await readyToScan("Find duplicates")) await call(() => api().find_duplicates());
});
$("last-duplicates").addEventListener("click", () => api().last_duplicates().then(reviewDuplicates).catch(failed));
$("discard").addEventListener("click", () => loadSettings().catch(failed));
$("save").addEventListener("click", () => saveSettings().catch(failed));

window.addEventListener("pywebviewready", async () => {
  await call(async () => {
    const next = await api().start();
    if (next.first_run) showPage("settings"); // no library folder chosen yet
    return next;
  });
  $("pick").disabled = $("scan").disabled = false;
});
