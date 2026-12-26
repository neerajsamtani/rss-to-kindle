const $ = id => document.getElementById(id);
const storage = sessionStorage;
// The sign-in outlives the tab. Everything else, including the PKCE exchange, stays in one tab.
const session = localStorage;
const redirect = location.origin + "/";
let config, mode, cursor, timer, section = "library", items = [], generation = 0;

function notice(message = "") {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}

function action(element, handler, event = "click") {
  element.addEventListener(event, async e => {
    e.preventDefault();
    const button = e.submitter || element;
    button.disabled = true;
    notice();
    try { await handler(); }
    catch (error) { notice(error.message); }
    finally { button.disabled = false; }
  });
}

function encode(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes)))
    .replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

function forgetSession() {
  session.removeItem("token");
  session.removeItem("refresh");
}

function signOut() {
  cache.clear();
  pending.clear();
  clearTimeout(timer);
  // Best effort: signing out here must work offline. No-cors because the reply is never read,
  // and keepalive because the page navigates away immediately.
  if (session.refresh) fetch(config.login + "/oauth2/revoke", {
    method: "POST", mode: "no-cors", keepalive: true,
    body: new URLSearchParams({token: session.refresh, client_id: config.client})
  }).catch(() => {});
  forgetSession();
  storage.clear();
  location.assign(config.login + "/logout?" + new URLSearchParams({
    client_id: config.client, logout_uri: redirect
  }));
}

async function signIn() {
  storage.state = crypto.randomUUID();
  storage.verifier = encode(crypto.getRandomValues(new Uint8Array(32)));
  const challenge = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(storage.verifier));
  location.assign(config.login + "/oauth2/authorize?" + new URLSearchParams({
    identity_provider: config.provider,
    response_type: "code", scope: "openid", client_id: config.client, redirect_uri: redirect,
    state: storage.state, code_challenge_method: "S256", code_challenge: encode(challenge)
  }));
}

async function finishSignIn() {
  const params = new URLSearchParams(location.search);
  if (params.has("url") && !params.has("code") && !params.has("error")) {
    const shared = params.get("url").trim();
    history.replaceState(null, "", "/");
    storage.removeItem("prefill");
    if (shared.length <= 4096 && /^https?:\/\//i.test(shared) && URL.canParse(shared))
      storage.prefill = shared;
    else notice("Share a valid HTTP or HTTPS link.");
  }
  if (params.has("code") || params.has("error")) {
    history.replaceState(null, "", "/");
    if (!storage.state || params.get("state") !== storage.state || !storage.verifier)
      throw Error("Sign-in was interrupted. Please sign in again.");
    storage.removeItem("state");
    if (!params.has("code")) {
      storage.removeItem("verifier");
      throw Error("Sign-in didn’t finish. Try again with your invited Google account.");
    }
    const response = await fetch(config.login + "/oauth2/token", {
      method: "POST", body: new URLSearchParams({
        grant_type: "authorization_code", client_id: config.client, redirect_uri: redirect,
        code: params.get("code"), code_verifier: storage.verifier
      })
    });
    storage.removeItem("verifier");
    if (!response.ok) throw Error("Sign-in expired. Please sign in again.");
    const tokens = await response.json();
    session.token = tokens.access_token;
    session.refresh = tokens.refresh_token;
  }
}

async function authenticate() {
  try { await finishSignIn(); }
  catch (error) {
    // A stale or forged callback must not end a sign-in that still works.
    if (!session.token) throw error;
    notice(error.message);
  }
  if (session.token) {
    $("account").hidden = false;
    $("welcome").hidden = true;
    $("intro").hidden = false;
    $("workspace").hidden = false;
    delete document.documentElement.dataset.auth;
    await switchTo("library");
    // Warm the other tabs without delaying Library. Failed reads retry on demand.
    for (const tab of ["feeds", "guides", "settings"]) readTab(tab).catch(() => {});
    if (storage.prefill) {
      $("link").value = storage.prefill;
      storage.removeItem("prefill");
      $("link").focus();
    }
  }
}

let renewal;
// Swap an expired access token for a new one. Parallel requests share one renewal. Returns false
// when the sign-in is over, and throws when it may still be valid, such as while offline.
function renew(expired) {
  if (session.token && session.token !== expired) return true;  // Another tab or request did it.
  if (!session.refresh) return false;
  return renewal ??= (async () => {
    const refresh = session.refresh;
    const response = await fetch(config.login + "/oauth2/token", {
      method: "POST", body: new URLSearchParams({
        grant_type: "refresh_token", client_id: config.client, refresh_token: refresh
      })
    });
    if (response.status === 400 || response.status === 401) return false;
    if (!response.ok) throw Error("Couldn’t renew your sign-in. Try again.");
    const {access_token} = await response.json();
    // Don't restore a session that was signed out while this was in flight.
    if (session.refresh !== refresh) return false;
    session.token = access_token;
    return true;
  })().finally(() => { renewal = undefined; });
}

async function api(path, method = "GET", body) {
  const send = () => fetch(config.api + path, {
    method, headers: { Authorization: "Bearer " + session.token, "Content-Type": "application/json" },
    body: JSON.stringify(body)
  });
  const token = session.token;
  let response = await send();
  if (response.status === 401 && await renew(token)) response = await send();
  if (response.status === 401 || response.status === 403) {
    ++generation;
    clearTimeout(timer);
    cache.clear();
    pending.clear();
    forgetSession();
    $("workspace").hidden = true;
    $("expiry-warning").hidden = true;
    $("account").hidden = true;
    $("intro").hidden = true;
    $("welcome").hidden = false;
    notice("Session expired. Please sign in again.");
    throw Error("Session expired. Please sign in again.");
  }
  const result = await response.json();
  if (!response.ok) throw Error(result.error || "Request failed. Try again.");
  return result;
}

function node(tag, text, className) {
  const el = document.createElement(tag);
  el.textContent = text;
  el.className = className;
  return el;
}

function card(item) {
  const row = node("li", "", "job-card");
  const main = node("div", "", "job-main");
  const side = node("div", "", "job-side");
  const controls = node("div", "", "actions");
  const add = (label, handler) => {
    const button = node("button", label, "quiet");
    action(button, handler);
    controls.append(button);
  };
  main.append(node("h3", item.title || item.url || (section === "guides" ? "New guide" : "Upload"), ""));
  if (section === "guides") {
    guideCard(item, main, side, add);
  } else if (section === "feeds") {
    const path = "/feeds/" + item.id;
    main.append(node("p", !item.enabled ? "Paused" : item.checked ?
      "Last checked " + new Date(item.checked).toLocaleString() : "Waiting for first check", "job-note"));
    if (item.enabled) add("Check now", async () => {
      await api(path, "POST");
      notice("Feed check queued. New articles will appear in Library.");
      setTimeout(() => {
        for (const tab of ["feeds", "library"]) {
          if (cache.has(tab)) cache.get(tab).updated = 0;
        }
        if (section !== "settings") refresh().catch(e => notice(e.message));
      }, 4000);
    });
    add(item.enabled ? "Pause" : "Resume", async () => {
      await api(path, "PATCH", {enabled: !item.enabled});
      changeFeeds(feeds => feeds.map(feed => feed.id === item.id ?
        {...feed, enabled: !item.enabled} : feed));
    });
    add("Remove", async () => {
      if (confirm("Remove this feed? Existing books will stay in your library.")) {
        await api(path, "DELETE");
        changeFeeds(feeds => feeds.filter(feed => feed.id !== item.id));
      }
    });
  } else {
    main.append(node("p", item.source + " · " + new Date(item.created).toLocaleString(), "job-note"));
    side.append(node("span", item.status, "status-pill status-" + item.status));
    if (item.downloadable) {
      add("Download", async () => {
        const {download} = await api("/jobs/" + item.id);
        if (!download) throw Error("This book has expired.");
        location.assign(download);
      });
      if (mode !== "preview") add("Send again", async () => {
        if (confirm("Send another copy to your Kindle?")) await submit({original: item.id});
      });
    } else if (item.url && ["failed", "interrupted", "uncertain"].includes(item.status)) {
      add("Use link", () => {
        if (!sending) pick(null);
        $("link").value = item.url;
        $("link").focus();
      });
    }
  }
  if (item.error) main.append(node("p", item.error, "job-note detail-error"));
  side.append(controls);
  row.append(main, side);
  return row;
}

function guideCard(item, main, side, add) {
  const path = "/dictionaries/" + item.id;
  const reading = item.status === "reading" && item.total;
  side.append(node("span", reading ? `reading ${item.done} of ${item.total}` : item.status,
    "status-pill status-" + item.status));
  if (item.status === "ready") {
    const devices = cache.get("guides").page.devices;
    const synced = devices.filter(device => device.installed.includes(item.id));
    if (synced.length) main.append(node("p", "On " + synced.map(d => d.name).join(", "), "job-note"));
    else if (devices.length) main.append(node("p", "Waiting for your Kindle to connect", "job-note"));
  }
  if (item.status === "failed") add("Try again", async () => {
    const guide = await api(path, "PATCH", {});
    changeGuides(guides => guides.map(other => other.id === item.id ? guide : other));
  });
  if (item.status === "ready") add("Download", async () => location.assign((await api(path)).download));
  add("Remove", async () => {
    if (!confirm("Remove this guide? Your Kindles will delete it at their next sync.")) return;
    await api(path, "DELETE");
    changeGuides(guides => guides.filter(other => other.id !== item.id));
  });
}

function changeGuides(change, devices = kindles => kindles) {
  if (!cache.has("guides")) {
    pending.delete("guides");
    if (section === "guides") refresh().catch(e => notice(e.message));
    return;
  }
  const {page: old} = cache.get("guides");
  const page = {...old, dictionaries: change(old.dictionaries), devices: devices(old.devices)};
  // Reading the list again right away could return it as it was before the change.
  pending.delete("guides");
  remember("guides", page);
  if (section === "guides") {
    clearTimeout(timer);
    display(page);
  }
}

// The Kindle whose command is on screen. It can't be shown again.
let paired;

function showDevices(devices) {
  $("devices").replaceChildren(...devices.map(device => {
    const row = node("li", "", ""), about = node("div", "", "");
    about.append(node("strong", device.name, ""), node("p", device.seen ?
      "Last synced " + new Date(device.seen).toLocaleString() : "Not connected yet", "job-note"));
    const remove = node("button", "Remove", "quiet");
    action(remove, async () => {
      if (!confirm("Remove " + device.name + "? It will stop receiving guides.")) return;
      await api("/devices/" + device.id, "DELETE");
      if (paired === device.id) $("pairing").hidden = true;
      changeGuides(guides => guides, all => all.filter(other => other.id !== device.id));
    });
    row.append(about, remove);
    return row;
  }));
}

let profile, editing = false;
$("profile").addEventListener("input", () => { editing = true; });

function updateReaders(emails) {
  profile.invitations = emails;
  remember("settings", profile);
  showReaders(emails);
}

function showReaders(emails) {
  $("members").hidden = !emails;
  $("invited").replaceChildren();
  for (const email of emails || []) {
    const row = node("li", email, "");
    const remove = node("button", "Remove", "quiet");
    action(remove, async () => {
      if (!confirm("Remove access for " + email + "?")) return;
      const result = await api("/invitations", "POST", {email, remove:true});
      updateReaders(result.invitations);
      $("invite-result").textContent = "Access removed.";
    });
    row.append(remove);
    $("invited").append(row);
  }
}

function showWarnings(warnings = []) {
  $("expiry-warning").hidden = !warnings.length;
  $("expiry-warning").textContent = warnings.length ?
    warnings.join(" ") + " Refresh cookies in Settings → Substack access." : "";
}

function parseExport(text, label) {
  try { return JSON.parse(text); }
  catch { throw Error("Paste only the JSON object under " + label + "."); }
}

function cookieEntry(entry) {
  if (typeof entry === "string") entry = {value: entry};
  if (!entry || typeof entry.value !== "string" || !/^[!-~]+$/.test(entry.value))
    throw Error("Each cookie needs a non-empty, single-line value.");
  let date = "";
  if (entry.expires != null) {
    if (!Number.isSafeInteger(entry.expires) || entry.expires < 0 || entry.expires > 253402300799)
      throw Error("Cookie expiry must be a Unix timestamp in seconds.");
    date = new Date(entry.expires * 1000).toISOString().slice(0, 10);
  }
  return {value: entry.value, date};
}

function cookieChanges() {
  if ($("clear-cookies").checked)
    return {substack_session_cookie: "", substack_connect_cookies: {}, expiries: {}};
  const session = $("session-cookie").value.trim();
  const publications = $("connections").value.trim();
  const changes = {expiries: {...profile.expiries}};
  if (session) {
    const entry = cookieEntry(['{', '[', '"'].includes(session[0]) ?
      parseExport(session, "SUBSTACK_SESSION_COOKIE") : session);
    changes.substack_session_cookie = entry.value;
    changes.expiries.session = entry.date;
  }
  if (publications) {
    const entries = parseExport(publications, "SUBSTACK_CONNECT_COOKIES");
    if (!entries || typeof entries !== "object" || Array.isArray(entries))
      throw Error("Paste the publication JSON object from SUBSTACK_CONNECT_COOKIES.");
    changes.substack_connect_cookies = {};
    for (const domain of profile.connected) delete changes.expiries[domain];
    for (const [domain, raw] of Object.entries(entries)) {
      if (!/^[a-z0-9.-]+\.[a-z]+$/.test(domain))
        throw Error("Each publication cookie needs a domain. Check the JSON block.");
      const entry = cookieEntry(raw);
      changes.substack_connect_cookies[domain] = entry.value;
      changes.expiries[domain] = entry.date;
    }
  }
  return changes;
}

function previewCookies() {
  const status = $("cookie-status");
  try {
    const changes = cookieChanges();
    const domains = changes.substack_connect_cookies ?
      Object.keys(changes.substack_connect_cookies) : profile.connected;
    const today = new Date().toISOString().slice(0, 10);
    const lines = [];
    function describe(label, date) {
      const expiry = !date ? "expiry unknown" : (date < today ? "expired " : "expires ") + date;
      lines.push(label + " · " + expiry);
    }
    if (changes.substack_session_cookie ?? profile.cookies)
      describe("Substack", changes.expiries.session);
    for (const domain of domains) describe(domain, changes.expiries[domain]);
    status.textContent = lines.join("\n") || "No cookies configured.";
  } catch (error) { status.textContent = error.message; }
}

for (const id of ["session-cookie", "connections", "clear-cookies"])
  $(id).addEventListener("input", previewCookies);

function showSettings(info) {
  profile = info;
  $("profile").reset();
  $("reader").textContent = info.email || "Your account";
  showWarnings(info.warnings);
  $("kindle").value = info.kindle_email;
  $("sender").value = info.sender_email;
  $("password").placeholder = info.password_saved ? "Saved · leave blank to keep" : "App password";
  $("forget-mail").hidden = !info.password_saved;
  $("openrouter").placeholder = info.openrouter_saved ? "Saved · leave blank to keep" : "sk-or-…";
  $("forget-openrouter").hidden = !info.openrouter_saved;
  $("delivery").checked = info.delivery !== "preview";
  $("automatic").checked = info.scheduled;
  $("notify").checked = info.notify;
  previewCookies();
  $("saved").textContent = "";
  $("invite-result").textContent = "";
  showReaders(info.invitations);
}

action($("profile"), async () => {
  $("saved").textContent = "Saving…";
  try {
    const data = {
      revision: profile.revision, kindle_email: $("kindle").value.trim(),
      sender_email: $("sender").value.trim(), notify: $("notify").checked,
      scheduled: $("automatic").checked, ...cookieChanges()
    };
    data.delivery = $("delivery").checked ? "smtp" : "preview";
    if ($("password").value) data.sender_password = $("password").value;
    if ($("clear-password").checked) data.sender_password = "";
    if ($("openrouter").value) data.openrouter_key = $("openrouter").value.trim();
    if ($("clear-openrouter").checked) data.openrouter_key = "";
    const info = await api("/settings", "PATCH", data);
    editing = false;
    remember("settings", info);
    const library = cache.get("library");
    if (library) {
      pending.delete("library");
      Object.assign(library.page, {mode: info.delivery, scheduled: info.scheduled, warnings: info.warnings});
    }
    if (cache.has("guides")) cache.get("guides").page.ready = info.openrouter_saved;
    if (picked && !sending) await offerGuide();
    showSettings(info);
    updateMode(info.delivery, info.scheduled);
    $("saved").textContent = "Settings saved.";
  } catch (error) { $("saved").textContent = error.message; }
}, "submit");

action($("invite-form"), async () => {
  const email = $("invite-email").value.trim();
  try {
    const result = await api("/invitations", "POST", {email});
    updateReaders(result.invitations);
    $("invite-form").reset();
    $("invite-result").textContent = "Access granted. Share the app link with " + email + ".";
  } catch (error) { $("invite-result").textContent = error.message; }
}, "submit");
action($("copy-link"), async () => {
  await navigator.clipboard.writeText(redirect);
  $("invite-result").textContent = "App link copied.";
});

function updateMode(currentMode, scheduled) {
  mode = currentMode;
  $("mode").textContent = mode === "preview" ? "Downloads only" : "Kindle delivery";
  $("description").textContent = mode === "preview"
    ? "Books are available for 30 days. Enable email delivery in Settings."
    : "New books are emailed to your Kindle and available here for 30 days.";
  $("send").textContent = sendLabel();
  if (!sending) $("upload").textContent = sendLabel();
  $("schedule").textContent = scheduled ?
    "Active feeds are checked every six hours." : "Use Check now or turn on automatic checks in Settings.";
}

// Keep only API responses in this document. Never persist forms or credentials.
const cache = new Map(), pending = new Map();
const paths = {library: "/jobs", feeds: "/feeds", guides: "/dictionaries", settings: "/settings"};
const processing = item => ["queued","fetching","extracting","reading","building","sending","retrying"].includes(item.status);

function remember(tab, page) {
  // Supersede any GET that started before a successful write.
  pending.delete(tab);
  cache.set(tab, {page, updated: Date.now()});
}

function readTab(tab) {
  if (pending.has(tab)) return pending.get(tab);
  const request = api(paths[tab]).then(page => {
    if (pending.get(tab) !== request) return cache.get(tab)?.page;
    const previous = cache.get(tab)?.page;
    if (tab === "library" && previous) {
      // Keep newly submitted jobs visible while the history index catches up.
      const ids = new Set(page.jobs.map(job => job.id));
      const missing = previous.jobs.filter(job => !ids.has(job.id));
      const overlaps = previous.jobs.some(job => ids.has(job.id));
      page.jobs.unshift(...missing.filter(job => job.local));
      if (previous.expanded && overlaps) {
        page.jobs.push(...missing.filter(job => !job.local));
        page.cursor = previous.cursor;
        page.expanded = true;
      }
    }
    remember(tab, page);
    return cache.get(tab)?.page;
  }).finally(() => {
    if (pending.get(tab) === request) pending.delete(tab);
  });
  pending.set(tab, request);
  return request;
}

function changeFeeds(change) {
  if (!cache.has("feeds")) {
    pending.delete("feeds");
    if (section === "feeds") refresh().catch(e => notice(e.message));
    return;
  }
  const page = {feeds: change(cache.get("feeds").page.feeds)};
  remember("feeds", page);
  if (section === "feeds") display(page);
}

function display(page) {
  if (section === "settings") {
    if (!editing) showSettings(page);
    $("preferences").hidden = false;
    return;
  }
  clearTimeout(timer);
  items = page.feeds || page.dictionaries || page.jobs;
  cursor = page.cursor;
  if (section === "library") {
    updateMode(page.mode, page.scheduled);
    showWarnings(page.warnings);
    if (items.slice(0, 30).some(processing))
      timer = setTimeout(() => refresh().catch(e => notice(e.message)), 3000);
  }
  if (section === "guides") {
    showDevices(page.devices);
    if (items.some(processing))
      timer = setTimeout(() => refresh().catch(e => notice(e.message)), 5000);
  }
  renderItems();
  $("more").hidden = !cursor;
}

async function refresh(older = false) {
  clearTimeout(timer);
  const current = ++generation;
  const tab = section;
  try {
    let page;
    if (older) {
      const next = await api("/jobs?cursor=" + cursor);
      if (current !== generation) return;
      page = {...next, jobs: items.concat(next.jobs), expanded: true};
      remember(tab, page);
    } else {
      page = await readTab(tab);
    }
    if (current === generation && page) display(page);
  } catch (error) {
    if (current === generation || !session.token) throw error;
  }
}

function renderItems() {
  const feeds = section === "feeds";
  const shown = items.filter(item => {
    if (section !== "library") return true;
    switch ($("filter").value) {
      case "available": return item.downloadable;
      case "processing": return processing(item);
      case "problems": return ["failed","uncertain","interrupted"].includes(item.status);
      default: return true;
    }
  });
  $("rows").replaceChildren(...shown.map(card));
  if (!shown.length) $("rows").append(node("li", feeds ? "Add a feed to start collecting articles." :
    section === "guides" ? "Upload an EPUB above to make its character guide." :
    !items.length ? "Your first request will appear here." :
    cursor ? "No matches yet. Load older requests to see more." : "No matching requests.", "empty-history"));
}
$("filter").addEventListener("change", renderItems);

async function switchTo(next) {
  ++generation;
  clearTimeout(timer);
  const cached = cache.get(next);
  if (!cached) {
    items = [];
    $("rows").replaceChildren();
  }
  section = next;
  document.querySelectorAll("nav button").forEach(button =>
    button.setAttribute("aria-pressed", button.id === next));
  $("subscribe").hidden = next !== "feeds";
  $("filter-label").hidden = next !== "library";
  $("rows").hidden = next === "settings";
  $("composer").hidden = next === "settings";
  $("kindles").hidden = next !== "guides";
  $("preferences").hidden = next !== "settings" || !cached;
  $("more").hidden = true;
  if (cached) {
    display(cached.page);
    if (Date.now() - cached.updated < 30000) return;
    refresh().catch(e => notice(e.message));
  } else {
    await refresh();
  }
}

async function submit(fields) {
  const key = JSON.stringify(fields);
  if (storage.fields !== key) {
    storage.fields = key;
    storage.request = crypto.randomUUID();
  }
  const job = await api("/jobs", "POST", {...fields, request_id: storage.request});
  storage.removeItem("fields");
  if (fields.url) $("link").value = "";
  notice("Request accepted. Check Library for progress.");
  $("filter").value = "all";
  const page = cache.get("library")?.page;
  if (page) remember("library", {...page, jobs: [{...job, local: true}, ...page.jobs.filter(item => item.id !== job.id)]});
  await switchTo("library");
}

action($("account"), signOut);
action($("enter"), signIn);
action($("submit"), () => submit({url: $("link").value.trim()}), "submit");
action($("subscribe"), async () => {
  const feed = await api("/feeds", "POST", {url: $("feed").value.trim()});
  $("feed").value = "";
  changeFeeds(feeds => [feed, ...feeds.filter(item => item.id !== feed.id)]);
}, "submit");
// The file waiting to be sent, and the upload it became. Trying again reuses that upload, so a
// lost answer can't send the book twice.
let picked = null, sending = null;

const sendLabel = () => mode === "preview" ? "Add to Library" : "Send to Kindle";

function pick(files) {
  const [file] = files || [];
  if (file) {
    const problem = files.length > 1 ? "Add one file at a time." :
      !/\.(pdf|epub)$/i.test(file.name) ? "Choose a PDF or EPUB." :
      !file.size ? "This file is empty." :
      file.size > 50 * 1024 ** 2 ? "Choose a file up to 50 MB." : "";
    $(picked ? "upload-error" : "pick-error").textContent = problem;
    if (problem) return;
  }
  picked = file ? {file} : null;
  $("pick-error").textContent = $("upload-error").textContent = "";
  $("submit").hidden = Boolean(file);
  $("file-form").hidden = !file;
  if (!file) return;
  $("file-name").textContent = file.name;
  $("file-size").textContent = file.name.split(".").pop().toUpperCase() + ", " +
    (file.size < 1e5 ? Math.ceil(file.size / 1e3) + " KB" : (file.size / 1e6).toFixed(1) + " MB");
  $("picked").ariaLabel = "Chosen file: " + file.name;
  $("title").value = file.name.replace(/\.[^.]*$/, "").normalize("NFC").slice(0, 200);
  $("link-kept").hidden = !$("link").value;
  $("picked").focus();
  offerGuide().catch(e => notice(e.message));
}

async function offerGuide() {
  const current = picked;
  $("guide-choice").hidden = true;
  $("make-guide").checked = false;
  // Sending waits until the guide choice is on screen.
  $("upload").disabled = /\.epub$/i.test(current.file.name);
  if (!$("upload").disabled) return;
  const page = cache.get("guides")?.page || await readTab("guides").catch(() => {});
  if (picked !== current) return;
  const ready = Boolean(page?.ready);
  $("make-guide").checked = ready;
  $("make-guide").disabled = !ready;
  $("guide-hint").hidden = !ready;
  $("guide-setup").hidden = ready;
  $("guide-choice").hidden = $("upload").disabled = false;
}

async function send(file, signal) {
  const post = await api("/uploads", "POST");
  signal.throwIfAborted();
  const body = new FormData();
  for (const [key,value] of Object.entries(post.fields)) body.append(key,value);
  body.append("file", file);
  // fetch can't report how much has been sent.
  await new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    const fail = () => reject(Error("The upload failed. Your file is still here, so you can try again."));
    request.upload.onprogress = event => {
      if (!event.lengthComputable) return;
      $("progress").value = event.loaded / event.total;
      $("upload").textContent = "Uploading " + Math.floor(100 * event.loaded / event.total) + "%";
    };
    request.onload = () => request.status < 300 ? resolve() : fail();
    request.onerror = fail;
    request.onabort = () => reject(signal.reason);
    signal.addEventListener("abort", () => request.abort());
    request.open("POST", post.url);
    request.send(body);
  });
  return post.upload;
}

function showSending(active) {
  sending = active;
  const guideReady = $("guide-hint").hidden === false;
  $("title").disabled = Boolean(active);
  $("make-guide").disabled = Boolean(active) || !guideReady;
  // The button stays focusable, so keyboard users don't lose their place.
  $("upload").ariaDisabled = active ? "true" : null;
  $("unpick").textContent = active ? "Cancel" : "Remove";
  $("unpick").disabled = false;
  $("progress").hidden = !active;
  $("progress").value = 0;
  $("upload-status").textContent = active ? "Uploading" : "";
  $("upload").textContent = active ? "Uploading…" : sendLabel();
}

$("file").addEventListener("change", () => {
  const files = [...$("file").files];
  // Cleared so that choosing the same file again still counts as a change.
  $("file").value = "";
  if (files.length) pick(files);
});
$("unpick").addEventListener("click", () => {
  if (sending) return sending.abort();
  pick(null);
  $("file").focus();
});
$("open-settings").addEventListener("click", () => switchTo("settings").catch(e => notice(e.message)));
$("file-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (sending) return;
  const current = picked, title = $("title").value.trim(), makeGuide = $("make-guide").checked;
  notice();
  $("upload-error").textContent = "";
  const controller = new AbortController();
  showSending(controller);
  try {
    current.upload ||= await send(current.file, controller.signal);
    $("unpick").disabled = true;
    $("progress").removeAttribute("value");
    $("upload").textContent = $("upload-status").textContent = "Adding…";
    await submit({upload: current.upload, title});
  } catch (error) {
    if (!controller.signal.aborted) $("upload-error").textContent = error.message;
    return;
  } finally {
    showSending(null);
  }
  // The book is in, so the form is done even if its guide can't be started.
  pick(null);
  $("notice").focus();
  if (!makeGuide) return;
  try {
    const guide = await api("/dictionaries", "POST", {upload: current.upload, title});
    changeGuides(guides => [guide, ...guides.filter(other => other.id !== guide.id)]);
    notice("Book accepted. Its character guide takes several minutes and will appear in Guides.");
  } catch (error) {
    notice("The book was accepted, but its guide was not started: " + error.message);
  }
});

const draggedFiles = event => event.dataTransfer?.types.includes("Files");
// Anywhere else on the page, a dropped file would replace the app.
for (const type of ["dragover", "drop"])
  document.documentElement.addEventListener(type, event => {
    if (draggedFiles(event)) event.preventDefault();
  });
$("composer").addEventListener("dragover", event => {
  if (draggedFiles(event) && !sending) $("composer").className = "submit-card dropping";
});
$("composer").addEventListener("dragleave", event => {
  if (!$("composer").contains(event.relatedTarget)) $("composer").className = "submit-card";
});
$("composer").addEventListener("drop", event => {
  $("composer").className = "submit-card";
  if (draggedFiles(event) && !sending) pick([...event.dataTransfer.files]);
});
action($("device-form"), async () => {
  const {token, ...device} = await api("/devices", "POST", {name: $("device-name").value.trim()});
  $("device-form").reset();
  $("pair-command").textContent =
    `curl -fsS -H 'Authorization: Bearer ${token}' ${config.api}/device/install | ssh -p 2222 root@KINDLE_IP sh`;
  paired = device.id;
  $("pairing").hidden = false;
  changeGuides(guides => guides, devices => [device, ...devices]);
}, "submit");
action($("copy-command"), async () => {
  await navigator.clipboard.writeText($("pair-command").textContent);
  notice("Command copied.");
});
document.querySelectorAll("nav button").forEach(button => action(button, () => switchTo(button.id)));
action($("more"), () => refresh(true));
// Another tab signed in or out. Reload so this one never shows a different reader's library.
addEventListener("storage", event => {
  if (event.key === "refresh" || event.key === null) location.reload();
});
fetch("config.json").then(response => response.json()).then(async settings => {
  config = settings;
  const google = config.provider === "Google";
  $("google").hidden = !google;
  $("enter-label").textContent = google ? "Continue with Google" : "Sign in";
  // "Dev" is the local persona picker in dev/library_server.py; Cognito rejects it.
  if (!google && config.provider !== "Dev") throw Error("Google sign-in setup is pending.");
  try { await authenticate(); }
  catch (error) {
    // Keep the sign-in when only loading failed, such as opening the page while offline.
    if (!session.token) {
      $("account").hidden = true;
      $("workspace").hidden = $("intro").hidden = true;
      $("welcome").hidden = false;
    }
    throw error;
  }
  finally { $("enter").disabled = false; }
}).catch(error => notice(error.message))
  .finally(() => { delete document.documentElement.dataset.auth; });
