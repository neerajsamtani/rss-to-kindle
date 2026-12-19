import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const script = readFileSync(new URL("../site/library.js", import.meta.url), "utf8");

async function load(provider, search = "") {
  const elements = new Map();
  function getElementById(id) {
    if (!elements.has(id)) elements.set(id, {
      hidden: true,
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
  vm.runInNewContext(script, {
    document: { getElementById, querySelectorAll: () => [] },
    location, sessionStorage, history: { replaceState() {} },
    URLSearchParams, crypto: webcrypto, TextEncoder, btoa,
    fetch: async url => {
      calls.push(url);
      return {json: async () => ({login: "https://login.example", client: "client", provider})};
    }
  });
  await new Promise(resolve => setImmediate(resolve));
  return { getElementById, location, sessionStorage, calls };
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
