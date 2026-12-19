const $ = id => document.getElementById(id);
const storage = sessionStorage;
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
    finally { button.disabled = button.id === "upload" && !$("file").files.length; }
  });
}

function encode(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes)))
    .replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

async function signIn() {
  if (storage.token) {
    storage.clear();
    location.assign(config.login + "/logout?" + new URLSearchParams({
      client_id: config.client, logout_uri: redirect
    }));
    return;
  }
  storage.state = crypto.randomUUID();
  storage.verifier = encode(crypto.getRandomValues(new Uint8Array(32)));
  const challenge = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(storage.verifier));
  location.assign(config.login + "/oauth2/authorize?" + new URLSearchParams({
    identity_provider: "Google",
    response_type: "code", scope: "openid", client_id: config.client, redirect_uri: redirect,
    state: storage.state, code_challenge_method: "S256", code_challenge: encode(challenge)
  }));
}

async function authenticate() {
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
    storage.token = (await response.json()).access_token;
  }
  if (storage.token) {
    $("account").hidden = false;
    await refresh();
    $("welcome").hidden = true;
    $("intro").hidden = false;
    $("workspace").hidden = false;
    if (storage.prefill) {
      $("link").value = storage.prefill;
      storage.removeItem("prefill");
      $("link").focus();
    }
  }
}

async function api(path, method = "GET", body) {
  const response = await fetch(config.api + path, {
    method, headers: { Authorization: "Bearer " + storage.token, "Content-Type": "application/json" },
    body: JSON.stringify(body)
  });
  if (response.status === 401 || response.status === 403) {
    storage.removeItem("token");
    $("workspace").hidden = true;
    $("expiry-warning").hidden = true;
    $("account").hidden = true;
    $("intro").hidden = true;
    $("welcome").hidden = false;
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
  main.append(node("h3", item.title || item.url || "PDF upload", ""));
  if (section === "feeds") {
    const path = "/feeds/" + item.id;
    main.append(node("p", !item.enabled ? "Paused" : item.checked ?
      "Last checked " + new Date(item.checked).toLocaleString() : "Waiting for first check", "job-note"));
    if (item.enabled) add("Check now", async () => {
      await api(path, "POST");
      notice("Feed check queued. New articles will appear in Library.");
      setTimeout(() => refresh().catch(e => notice(e.message)), 4000);
    });
    add(item.enabled ? "Pause" : "Resume", async () => {
      await api(path, "PATCH", {enabled: !item.enabled});
      await refresh();
    });
    add("Remove", async () => {
      if (confirm("Remove this feed? Existing books will stay in your library.")) {
        await api(path, "DELETE");
        await refresh();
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
      add("Use link", () => { $("link").value = item.url; $("link").focus(); });
    }
  }
  if (item.error) main.append(node("p", item.error, "job-note detail-error"));
  side.append(controls);
  row.append(main, side);
  return row;
}

let profile;

function showReaders(emails) {
  $("members").hidden = !emails;
  $("invited").replaceChildren();
  for (const email of emails || []) {
    const row = node("li", email, "");
    const remove = node("button", "Remove", "quiet");
    action(remove, async () => {
      if (!confirm("Remove access for " + email + "?")) return;
      const result = await api("/invitations", "POST", {email, remove:true});
      showReaders(result.invitations);
      $("invite-result").textContent = "Access removed.";
    });
    row.append(remove);
    $("invited").append(row);
  }
}

function showWarnings(warnings = []) {
  $("expiry-warning").hidden = !warnings.length;
  $("expiry-warning").textContent = warnings.length ?
    warnings.join(" ") + " Update dates and cookies in Settings → Substack access." : "";
}

function publicationDates(domains, dates) {
  $("publication-expiries").replaceChildren(...domains.map(domain => {
    const label = node("label", domain + " expiry (optional, UTC)", "");
    const input = document.createElement("input");
    input.type = "date";
    input.dataset.domain = domain;
    input.value = dates[domain] || "";
    label.append(input);
    return label;
  }));
}

function expiryDates() {
  const dates = {session: $("session-expiry").value};
  for (const input of document.querySelectorAll("#publication-expiries input"))
    dates[input.dataset.domain] = input.value;
  return dates;
}

$("connections").addEventListener("input", () => {
  const text = $("connections").value.trim();
  let domains = profile.connected;
  if (text) {
    try { domains = Object.keys(JSON.parse(text)); }
    catch { return; }
  }
  publicationDates(domains, {...profile.expiries, ...expiryDates()});
});

function showSettings(info) {
  profile = info;
  $("profile").reset();
  $("reader").textContent = info.email || "Your account";
  showWarnings(info.warnings);
  $("kindle").value = info.kindle_email;
  $("sender").value = info.sender_email;
  $("password").placeholder = info.password_saved ? "Saved · leave blank to keep" : "App password";
  $("forget-mail").hidden = !info.password_saved;
  $("delivery").checked = info.delivery !== "preview";
  $("automatic").checked = info.scheduled;
  $("notify").checked = info.notify;
  $("session-expiry").value = info.expiries.session || "";
  publicationDates(info.connected, info.expiries);
  $("cookie-status").textContent = (info.cookies ? "Session saved." : "No session saved.") +
    (info.connected.length ? " Connected sites · " + info.connected.join(", ") : "");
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
      scheduled: $("automatic").checked, expiries: expiryDates()
    };
    data.delivery = $("delivery").checked ? "smtp" : "preview";
    if ($("password").value) data.sender_password = $("password").value;
    if ($("clear-password").checked) data.sender_password = "";
    if ($("clear-cookies").checked) {
      data.substack_session_cookie = "";
      data.substack_connect_cookies = {};
    } else {
      if ($("session-cookie").value) data.substack_session_cookie = $("session-cookie").value;
      if ($("connections").value.trim()) {
        try { data.substack_connect_cookies = JSON.parse($("connections").value); }
        catch { throw Error("Enter publication cookies as a JSON object."); }
      }
    }
    const info = await api("/settings", "PATCH", data);
    showSettings(info);
    updateMode(info.delivery, info.scheduled);
    $("saved").textContent = "Settings saved.";
  } catch (error) { $("saved").textContent = error.message; }
}, "submit");

action($("invite-form"), async () => {
  const email = $("invite-email").value.trim();
  try {
    const result = await api("/invitations", "POST", {email});
    showReaders(result.invitations);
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
  $("send").textContent = mode === "preview" ? "Create EPUB" : "Send to Kindle";
  $("schedule").textContent = scheduled ?
    "Active feeds are checked every six hours." : "Use Check now or turn on automatic checks in Settings.";
}

async function refresh(older = false) {
  clearTimeout(timer);
  const current = ++generation;
  const settings = section === "settings";
  $("filter-label").hidden = section !== "library";
  $("rows").hidden = settings;
  $("composer").hidden = settings;
  $("preferences").hidden = true;
  $("profile").reset();
  $("more").hidden = true;
  if (settings) {
    const info = await api("/settings");
    if (current !== generation) return;
    showSettings(info);
    $("preferences").hidden = false;
    return;
  }
  const feeds = section === "feeds";
  const page = await api(feeds ? "/feeds" : "/jobs" + (older ? "?cursor=" + cursor : ""));
  if (current !== generation) return;
  if (!feeds) { updateMode(page.mode, page.scheduled); showWarnings(page.warnings); }
  items = older ? items.concat(page.jobs) : page.feeds || page.jobs;
  cursor = page.cursor;
  renderItems();
  $("more").hidden = !cursor;
  if (!feeds && !older && items.some(item =>
      ["queued","fetching","extracting","building","sending"].includes(item.status)))
    timer = setTimeout(() => refresh().catch(e => notice(e.message)), 3000);
}

function renderItems() {
  const feeds = section === "feeds";
  const shown = items.filter(item => {
    if (feeds) return true;
    switch ($("filter").value) {
      case "available": return item.downloadable;
      case "processing": return ["queued","fetching","extracting","building","sending","retrying"].includes(item.status);
      case "problems": return ["failed","uncertain","interrupted"].includes(item.status);
      default: return true;
    }
  });
  $("rows").replaceChildren(...shown.map(card));
  if (!shown.length) $("rows").append(node("li", feeds ? "Add a feed to start collecting articles." :
    !items.length ? "Your first request will appear here." :
    cursor ? "No matches yet. Load older requests to see more." : "No matching requests.", "empty-history"));
}
$("filter").addEventListener("change", renderItems);

async function switchTo(next) {
  if (section !== next) $("rows").replaceChildren();
  section = next;
  document.querySelectorAll("nav button").forEach(button =>
    button.setAttribute("aria-pressed", button.id === next));
  $("subscribe").hidden = next !== "feeds";
  await refresh();
}

async function submit(fields) {
  const key = JSON.stringify(fields);
  if (storage.fields !== key) {
    storage.fields = key;
    storage.request = crypto.randomUUID();
  }
  const job = await api("/jobs", "POST", {...fields, request_id: storage.request});
  storage.removeItem("fields");
  $("link").value = "";
  notice("Request accepted. Check Library for progress.");
  $("filter").value = "all";
  await switchTo("library");
  // DynamoDB secondary indexes can lag the successful write.
  if (!items.some(item => item.id === job.id))
    timer = setTimeout(() => refresh().catch(e => notice(e.message)), 2000);
}

action($("account"), signIn);
action($("enter"), signIn);
action($("submit"), () => submit({url: $("link").value.trim()}), "submit");
action($("subscribe"), async () => {
  await api("/feeds", "POST", {url: $("feed").value.trim()});
  $("feed").value = "";
  await refresh();
}, "submit");
$("file").onchange = () => { $("upload").disabled = !$("file").files.length; };
action($("upload"), async () => {
  const file = $("file").files[0];
  if (!file || file.size > 50 * 1024 ** 2) throw Error("Choose a PDF up to 50 MiB.");
  const post = await api("/uploads", "POST");
  const body = new FormData();
  for (const [key,value] of Object.entries(post.fields)) body.append(key,value);
  body.append("file", file);
  const response = await fetch(post.url, {method:"POST", body});
  if (!response.ok) throw Error("PDF upload failed. Try again.");
  await submit({upload:post.upload});
  $("file").value = "";
});
document.querySelectorAll("nav button").forEach(button => action(button, () => switchTo(button.id)));
action($("more"), () => refresh(true));
fetch("config.json").then(response => response.json()).then(async settings => {
  config = settings;
  if (config.provider !== "Google") { notice("Google sign-in setup is pending."); return; }
  $("google").removeAttribute("hidden");
  $("enter-label").textContent = "Continue with Google";
  try { await authenticate(); }
  catch (error) { storage.removeItem("token"); $("account").hidden = true; throw error; }
  finally { $("enter").disabled = false; }
}).catch(error => notice(error.message));
