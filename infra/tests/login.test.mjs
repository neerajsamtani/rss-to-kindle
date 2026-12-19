import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const script = readFileSync(new URL("../site/library.js", import.meta.url), "utf8");

async function load(provider, search = "", respond) {
  const elements = new Map();
  function getElementById(id) {
    if (!elements.has(id)) elements.set(id, {
      hidden: true, value: "", checked: false,
      reset() {}, replaceChildren() {}, setAttribute() {},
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
    clear() { delete this.token; },
    removeItem(key) { delete this[key]; }
  };
  const calls = [];
  const context = vm.createContext({
    document: { getElementById, querySelectorAll: () => [] },
    location, sessionStorage, history: { replaceState() {} },
    URLSearchParams, crypto: webcrypto, TextEncoder, btoa,
    clearTimeout, Option: class {},
    fetch: async (url, options) => {
      calls.push(url);
      if (options) return {ok:true, status:200, json:async () => respond(options)};
      return {json: async () => ({login: "https://login.example", client: "client", provider})};
    }
  });
  vm.runInContext(script, context);
  await new Promise(resolve => setImmediate(resolve));
  return { getElementById, location, sessionStorage, calls, context };
}

for (const provider of ["Google", "COGNITO"]) {
  test(provider + " uses the correct authorization code flow with PKCE", async () => {
    const { getElementById, location, sessionStorage } = await load(provider);
    if (provider === "Google") {
      assert.equal(getElementById("enter-label").textContent, "Continue with Google");
      assert.ok(!getElementById("google").hidden);
    }
    await getElementById("enter").click({preventDefault() {}});
    assert.equal(location.next.pathname, "/oauth2/authorize");
    const params = location.next.searchParams;
    assert.equal(params.get("identity_provider"), provider === "Google" ? "Google" : null);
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
    servers: ["smtp.gmail.com"], smtp_host: "smtp.gmail.com", delivery: "preview",
    password_saved: true, connected: [], email: "reader@example.org", days: 3,
    sender_email: "reader@gmail.com", kindle_email: "reader@kindle.com",
    can_send: true, can_schedule: true, scheduled: false, revision: 4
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
  await vm.runInContext('switchTo("settings")', context);
  assert.equal(get("members").hidden, false);
});
