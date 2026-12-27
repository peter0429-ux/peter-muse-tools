import test from "node:test";
import assert from "node:assert/strict";
import { parseAuthImportText } from "../src/workbuddy/auth-import.mjs";

test("imports the plaintext WorkBuddy CLI auth snapshot shape", () => {
  const parsed = parseAuthImportText(
    JSON.stringify({
      auth: {
        accessToken: "access-1",
        refreshToken: "refresh-1",
        domain: "www.workbuddy.ai",
      },
      account: { uid: "user-1", nickname: "海外号", type: "personal" },
    }),
  );
  assert.equal(parsed.regionId, "intl");
  assert.equal(parsed.token.accessToken, "access-1");
  assert.equal(parsed.token.refreshToken, "refresh-1");
  assert.equal(parsed.account.uid, "user-1");
  assert.equal(parsed.account.nickname, "海外号");
  assert.equal(parsed.account.accountType, "personal");
});

test("imports a flat token JSON and honors an explicit region", () => {
  const parsed = parseAuthImportText(
    JSON.stringify({ accessToken: "access-2", refreshToken: "refresh-2", uid: "user-2" }),
    { region: "intl" },
  );
  assert.equal(parsed.regionId, "intl");
  assert.equal(parsed.account.uid, "user-2");
});

test("encrypted desktop auth envelopes are refused with a clear hint", () => {
  assert.throws(
    () =>
      parseAuthImportText(
        JSON.stringify({
          auth: { accessToken: { $wbEncrypted: 1, envelope: "cipher" }, refreshToken: "refresh-1" },
        }),
      ),
    (error) => error.code === "AUTH_ENCRYPTED",
  );
});

test("a missing access token is rejected", () => {
  assert.throws(
    () => parseAuthImportText(JSON.stringify({ refreshToken: "refresh-only" })),
    (error) => error.code === "AUTH_IMPORT_MISSING_TOKEN",
  );
});
