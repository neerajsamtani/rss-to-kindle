import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const script = readFileSync(new URL("../site/library.js", import.meta.url), "utf8");

async function load(provider, search = "", respond, saved = {}) {
  const elements = new Map();
  function getElementById(id) {
    if (!elements.has(id)) elements.set(id, {
      hidden: true, value: "", checked: false,
      append() {}, reset() {}, replaceChildren(...rows) { this.rows = rows; }, setAttribute() {}, focus() {},
      addEventListener(type, handler) { this[type] = handler; },
      removeAttribute(attr) { delete this[attr]; }
    });
    return elements.get(id);
  }
  const location = {
    origin: "https://library.example", search,
    assign(url) { this.next = new URL(url); }
  };
  const sessionStorage = {
    clear() { for (const key of ["state", "verifier", "prefill"]) delete this[key]; },
    removeItem(key) { delete this[key]; }
  };
  const localStorage = { ...saved, removeItem(key) { delete this[key]; } };
  const calls = [];
  const context = vm.createContext({
    document: { documentElement: { dataset: {}, addEventListener() {} }, getElementById, querySelectorAll: () => [], createElement: () => ({append() {}, addEventListener() {}}) },
    location, sessionStorage, localStorage, addEventListener() {}, history: { replaceState() {} },
    URL, URLSearchParams, crypto: webcrypto, TextEncoder, btoa,
    clearTimeout, setTimeout() {},
    fetch: async (url, options) => {
      calls.push(url);
      if (options) {
        const result = await respond(options, url);
        const status = Number(result?.status) || 200;  // Jobs also have a textual status.
        return {ok: status < 400, status, json: async () => structuredClone(result)};
      }
      return {json: async () => ({api: "", login: "https://login.example", client: "client", provider})};
    }
  });
  vm.runInContext(script, context);
  await new Promise(resolve => setImmediate(resolve));
  return { getElementById, location, sessionStorage, localStorage, calls, context };
}

{
  const provider = "Google";
  test(provider + " uses the correct authorization code flow with PKCE", async () => {
    const { getElementById, location, sessionStorage } = await load(provider);
    if (provider === "Google") {
      assert.equal(getElementById("enter-label").textContent, "Continue with Google");
      assert.ok(!getElementById("google").hidden);
    }
    await getElementById("enter").click({preventDefault() {}});
    assert.equal(location.next.pathname, "/oauth2/authorize");
    const params = location.next.searchParams;
    assert.equal(params.get("identity_provider"), "Google");
    assert.equal(params.get("state"), sessionStorage.state);
    assert.equal(params.get("response_type"), "code");
    assert.equal(params.get("code_challenge_method"), "S256");
    assert.equal(params.get("code_challenge").length, 43);
    assert.ok(!location.next.href.includes(sessionStorage.verifier));
  });
}

test("reject an unsolicited callback before token exchange", async () => {
  const { calls, getElementById } = await load("Google", "?code=fake&state=untrusted");
  assert.deepEqual(calls, ["config.json"]);
  assert.match(getElementById("notice").textContent, /interrupted/);
});

test("settings preserve blank credentials and keep invites admin-only", async () => {
  const info = {
    expiries: {}, delivery: "preview",
    password_saved: true, connected: [], email: "reader@example.org", notify: false,
    sender_email: "reader@gmail.com", kindle_email: "reader@kindle.com",
     scheduled: false, revision: 4
  };
  let saved;
  const { getElementById: get, context } = await load("Google", "", options => {
    if (options.method === "PATCH") saved = JSON.parse(options.body);
    return info;
  });
  await vm.runInContext('switchTo("settings")', context);
  assert.equal(get("members").hidden, true);
  assert.equal(get("preferences").hidden, false);
  get("automatic").checked = true;
  await get("profile").submit({preventDefault() {}});
  assert.equal(saved.scheduled, true);
  assert.equal(saved.delivery, "preview");
  assert.equal(saved.revision, 4);
  assert.equal("sender_password" in saved, false);
  assert.equal("substack_session_cookie" in saved, false);
  info.invitations = [];
  await vm.runInContext("refresh()", context);
  await vm.runInContext('switchTo("settings")', context);
  assert.equal(get("members").hidden, false);
});

test("Shortcut URL waits for login without submitting any jobs", async () => {
  const url = "https://news.example/story?a=1&b=2";
  const app = await load("Google", "?url=" + encodeURIComponent(url), () => ({jobs:[], mode:"preview"}));
  assert.equal(app.sessionStorage.prefill, url);
  assert.deepEqual(app.calls, ["config.json"]);
  app.location.search = "";
  app.localStorage.token = "example";
  await vm.runInContext("authenticate()", app.context);
  assert.equal(app.getElementById("link").value, url);
  assert.equal(app.sessionStorage.prefill, undefined);
  const bad = await load("Google", "?url=javascript:alert(1)");
  assert.equal(bad.sessionStorage.prefill, undefined);
});

test("the local Dev provider runs the same PKCE flow without Google branding", async () => {
  const { getElementById, location } = await load("Dev");
  assert.equal(getElementById("enter-label").textContent, "Sign in");
  assert.ok(getElementById("google").hidden);
  await getElementById("enter").click({preventDefault() {}});
  assert.equal(location.next.searchParams.get("identity_provider"), "Dev");
  assert.equal(location.next.searchParams.get("code_challenge_method"), "S256");
});

test("unconfigured sign-in does not redirect to password login", async () => {
  const app = await load("setup");
  assert.match(app.getElementById("notice").textContent, /setup is pending/);
});

test("Library filters combine downloads, pending work and errors", async () => {
  const app = await load("Google", "", () => ({
    mode: "preview", jobs: [
      {status:"ready", downloadable:true}, {status:"failed"},
      {status:"building"}, {status:"uncertain"}
    ]
  }));
  await vm.runInContext('refresh()', app.context);
  const select = app.getElementById("filter");
  for (const [filter, count] of [["available",1],["problems",2],["processing",1],["all",4]]) {
    select.value = filter;
    select.change();
    assert.equal(app.getElementById("rows").rows.length, count);
  }
});

const tabs = {
  "/jobs": {jobs: [{id:"book", status:"ready"}], mode:"preview"},
  "/feeds": {feeds: [{id:"feed", url:"https://news.example/feed", enabled:true}]},
  "/settings": {expiries:{}, connected:[], delivery:"preview", kindle_email:"", sender_email:"me@example.org"}
};

test("login warms other tabs and repeated navigation needs no requests", async () => {
  const app = await load("Google", "", (_, path) => tabs[path]);
  app.localStorage.token = "example";
  await vm.runInContext("authenticate()", app.context);
  await new Promise(resolve => setImmediate(resolve));
  for (const tab of ["feeds", "settings", "library", "feeds"]) {
    await vm.runInContext(`switchTo("${tab}")`, app.context);
  }
  assert.deepEqual(app.calls, ["config.json", "/jobs", "/feeds", "/dictionaries", "/settings"]);
  assert.equal(vm.runInContext("items[0].id", app.context), "feed");
});

test("a pending prefetch is shared and cannot replace another tab", async () => {
  const slow = Promise.withResolvers();
  const app = await load("Google", "", (_, path) => path === "/feeds" ? slow.promise : tabs[path]);
  app.localStorage.token = "example";
  await vm.runInContext("authenticate()", app.context);
  const waiting = vm.runInContext('switchTo("feeds")', app.context);
  await vm.runInContext('switchTo("library")', app.context);
  slow.resolve(tabs["/feeds"]);
  await waiting;
  assert.equal(vm.runInContext("items[0].id", app.context), "book");
  assert.equal(app.calls.filter(path => path === "/feeds").length, 1);
});

test("stale settings render immediately and a refresh preserves unsaved edits", async () => {
  const slow = Promise.withResolvers();
  const app = await load("Google", "", () => slow.promise);
  app.context.info = tabs["/settings"];
  await vm.runInContext('remember("settings", info); cache.get("settings").updated = 0; switchTo("settings")', app.context);
  const sender = app.getElementById("sender");
  assert.equal(sender.value, "me@example.org");
  sender.value = "draft@example.org";
  app.getElementById("profile").input();
  slow.resolve({...tabs["/settings"], sender_email:"new@example.org"});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(sender.value, "draft@example.org");
});

test("a late feed refresh cannot undo a successful addition", async () => {
  const slow = Promise.withResolvers();
  const app = await load("Google", "", options => options.method === "POST" ?
    {id:"new", enabled:true} : slow.promise);
  app.context.page = tabs["/feeds"];
  await vm.runInContext('remember("feeds", page); cache.get("feeds").updated = 0; switchTo("feeds")', app.context);
  await app.getElementById("subscribe").submit({preventDefault() {}});
  slow.resolve(tabs["/feeds"]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(vm.runInContext('items.map(i => i.id).join(",")', app.context), "new,feed");
});

test("a new job stays visible through index lag and is replaced once indexed", async () => {
  const job = {id:"new", status:"queued"};
  let page = tabs["/jobs"];
  const app = await load("Google", "", options => options.method === "POST" ? job : page);
  await vm.runInContext('switchTo("library");', app.context);
  await vm.runInContext('submit({url:"https://news.example/story"})', app.context);
  assert.deepEqual(app.calls, ["config.json", "/jobs", "/jobs"]);
  await vm.runInContext("refresh()", app.context);
  assert.equal(vm.runInContext("items[0].status", app.context), "queued");
  page = {...page, jobs: [{...job, status:"ready"}, ...page.jobs]};
  await vm.runInContext("refresh()", app.context);
  assert.equal(vm.runInContext("items.length", app.context), 2);
  assert.equal(vm.runInContext("items[0].status", app.context), "ready");
});

test("CLI cookie JSON previews domains and sends raw values with UTC expiry dates", async () => {
  let saved;
  const app = await load("Google", "", options => {
    if (options.method === "PATCH") saved = JSON.parse(options.body);
    return {...tabs["/settings"], connected:["old.example"], expiries:{"old.example":"2025-05-01"}};
  });
  await vm.runInContext('switchTo("settings")', app.context);
  const get = app.getElementById;
  get("session-cookie").value = JSON.stringify({value:"synthetic%2Bsession", expires:1893456000});
  get("connections").value = JSON.stringify({
    "daily.example": {value:"synthetic%3Apublication", expires:946684799},
    "weekly.example": {value:"synthetic-weekly"}
  });
  get("connections").input();
  const preview = get("cookie-status").textContent;
  assert.match(preview, /2030-01-01/);
  assert.match(preview, /daily.example · expired 1999-12-31/);
  assert.match(preview, /weekly.example · expiry unknown/);
  assert.doesNotMatch(preview, /synthetic|old.example/);
  await get("profile").submit({preventDefault() {}});
  assert.equal(saved.substack_session_cookie, "synthetic%2Bsession");
  assert.deepEqual(saved.substack_connect_cookies, {
    "daily.example":"synthetic%3Apublication", "weekly.example":"synthetic-weekly"
  });
  assert.deepEqual(saved.expiries, {
    session:"2030-01-01", "daily.example":"1999-12-31", "weekly.example":""
  });
});

test("invalid cookie imports stay local and errors never echo values", async () => {
  const app = await load("Google", "", () => tabs["/settings"]);
  await vm.runInContext('switchTo("settings")', app.context);
  const get = app.getElementById;
  for (const [session, publications] of [
    ['{"value":"synthetic"', ""],
    ['{"value":"synthetic","expires":1893456000000}', ""],
    ["", '{"value":"synthetic"}'],
    ["", '{"daily.example":{"value":false}}'],
    ["", '[]']
  ]) {
    get("session-cookie").value = session;
    get("connections").value = publications;
    await get("profile").submit({preventDefault() {}});
    assert.ok(get("saved").textContent);
    assert.doesNotMatch(get("saved").textContent, /synthetic/);
  }
  assert.deepEqual(app.calls, ["config.json", "/settings"]);
});

test("blank inputs retain saved dates and replacement cookies clear obsolete dates", async () => {
  const expiries = {session:"2030-01-01", "daily.example":"2029-01-01"};
  const app = await load("Google", "", () => ({
    ...tabs["/settings"], cookies:true, connected:["daily.example"], expiries
  }));
  await vm.runInContext('switchTo("settings")', app.context);
  const changes = () => JSON.parse(vm.runInContext("JSON.stringify(cookieChanges())", app.context));
  assert.deepEqual(changes(), {expiries});
  app.getElementById("session-cookie").value = '{"value":"replacement"}';
  assert.deepEqual(changes().expiries, {...expiries, session:""});
  app.getElementById("clear-cookies").checked = true;
  assert.deepEqual(changes(), {substack_session_cookie:"", substack_connect_cookies:{}, expiries:{}});
});

const saved = {token: "old", refresh: "refresh"};
const signIn = "https://login.example/oauth2/";
const settle = () => new Promise(resolve => setTimeout(resolve, 10));

// An API that accepts only the renewed token, with a configurable token endpoint.
const expired = renew => (options, url) => url.startsWith(signIn) ? renew(options, url) :
  options.headers.Authorization === "Bearer new" ? tabs[url] || {dictionaries: [], devices: []} : {status: 401};

test("a saved sign-in renews its expired access token once for parallel requests", async () => {
  let body;
  const app = await load("Google", "", expired(options => {
    body = options.body;
    return {access_token: "new"};
  }), saved);
  await settle();
  assert.equal(body.get("grant_type"), "refresh_token");
  assert.equal(body.get("refresh_token"), "refresh");
  assert.equal(app.localStorage.token, "new");
  assert.equal(app.localStorage.refresh, "refresh");
  assert.equal(vm.runInContext("items[0].id", app.context), "book");
  app.localStorage.token = "old";
  await vm.runInContext('Promise.all([api("/jobs"), api("/feeds"), api("/settings")])', app.context);
  assert.equal(app.calls.filter(url => url === signIn + "token").length, 2);
});

test("a rejected renewal ends the sign-in", async () => {
  const app = await load("Google", "", expired(() => ({status: 400})), saved);
  await settle();
  assert.equal(app.localStorage.token, undefined);
  assert.equal(app.localStorage.refresh, undefined);
  assert.equal(app.getElementById("welcome").hidden, false);
  assert.match(app.getElementById("notice").textContent, /expired/);
});

test("being offline or a server error keeps the sign-in", async () => {
  for (const renew of [() => ({status: 503}), () => { throw Error("offline"); }]) {
    const app = await load("Google", "", expired(renew), saved);
    await settle();
    assert.equal(app.localStorage.refresh, "refresh");
    assert.equal(app.getElementById("workspace").hidden, false);
    assert.equal(app.getElementById("notice").hidden, false);
  }
});

test("a forged callback does not end a saved sign-in", async () => {
  const app = await load("Google", "?error=x&state=y", (_, url) => tabs[url], {...saved, token: "new"});
  await settle();
  assert.equal(app.localStorage.refresh, "refresh");
  assert.equal(app.getElementById("workspace").hidden, false);
});

test("signing out revokes the refresh token, even offline or during a renewal", async () => {
  const slow = Promise.withResolvers();
  let revoked;
  const app = await load("Google", "", expired((options, url) => {
    if (url.endsWith("/token")) return slow.promise;
    revoked = options.body.get("token");
    throw Error("offline");
  }), saved);
  await app.getElementById("account").click({preventDefault() {}});
  assert.equal(revoked, "refresh");
  assert.equal(app.location.next.pathname, "/logout");
  slow.resolve({access_token: "new"});
  await settle();
  assert.equal(app.localStorage.token, undefined);
  assert.equal(app.localStorage.refresh, undefined);
});
