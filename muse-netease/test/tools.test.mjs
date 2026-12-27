import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { makeTools, callTool, tempHome, setAccountResponse } from "./helpers.mjs";

const SONG = (id, name) => ({
  id,
  name,
  ar: [{ id: 6452, name: "周杰伦" }],
  al: { id: 18915, name: "叶惠美" },
  dt: 269000,
  fee: 1,
  alia: [],
});

test("tool list is complete and read-only mode removes account writes", () => {
  const { tools } = makeTools({ jar: {} });
  const names = tools.definitions.map((definition) => definition.name).sort();
  assert.equal(names.length, 29);
  assert.ok(names.includes("netease_search"));
  assert.ok(names.includes("netease_update_playlist_tracks"));
  assert.ok(names.includes("netease_login_qr_start"));

  const { tools: readOnly } = makeTools({ jar: {}, readOnly: true });
  const readOnlyNames = readOnly.definitions.map((definition) => definition.name);
  assert.equal(readOnlyNames.length, 22);
  assert.ok(!readOnlyNames.includes("netease_like_song"));
  assert.ok(!readOnlyNames.includes("netease_delete_playlist"));
  assert.ok(readOnlyNames.includes("netease_login_qr_start"));
  assert.match(readOnly.instructions, /只读模式/);
  for (const definition of tools.definitions) {
    assert.equal(definition.inputSchema.additionalProperties, false);
    assert.ok(definition.description);
    assert.ok(definition.annotations.title);
  }
});

test("login status: logged out, logged in, and expired", async (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));

  const anon = makeTools({ jar: {}, home, cookieFile: path.join(home, "cookie.json") });
  const anonResult = await callTool(anon.tools, "netease_login_status", {});
  assert.equal(anonResult.data.logged_in, false);

  const logged = makeTools({
    jar: { MUSIC_U: "u" },
    home,
    cookieFile: path.join(home, "cookie.json"),
    routes: { "/weapi/w/nuser/account/get": () => setAccountResponse(42, "登录用户") },
  });
  const loggedResult = await callTool(logged.tools, "netease_login_status", {});
  assert.equal(loggedResult.data.logged_in, true);
  assert.equal(loggedResult.data.nickname, "登录用户");
  assert.equal(loggedResult.data.user_id, 42);

  const expired = makeTools({
    jar: { MUSIC_U: "old" },
    home,
    cookieFile: path.join(home, "cookie.json"),
    routes: { "/weapi/w/nuser/account/get": () => ({ code: 200, account: null, profile: null }) },
  });
  const expiredResult = await callTool(expired.tools, "netease_login_status", {});
  assert.equal(expiredResult.data.logged_in, false);
  assert.match(expiredResult.data.hint, /失效/);
});

test("login QR start returns an image and writes a QR file", async (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const { tools, calls } = makeTools({
    jar: {},
    home,
    cookieFile: path.join(home, "cookie.json"),
    routes: {
      "/weapi/login/qrcode/unikey": () => ({ code: 200, unikey: "qr-key" }),
    },
  });
  const result = await tools.callTool("netease_login_qr_start", {});
  assert.equal(result.isError, undefined);
  assert.deepEqual(result.content.map((item) => item.type), ["image", "text"]);
  const text = result.content.find((item) => item.type === "text").text;
  const data = JSON.parse(text);
  assert.equal(data.ok, true);
  assert.equal(data.login_key, "w:qr-key");
  assert.equal(data.mode, undefined);
  assert.match(fs.readFileSync(path.join(home, "login-qr.png")).subarray(0, 4).toString("hex"), /^89504e47/);
  assert.ok(data.qr_text.includes("█"));
  assert.equal(calls.length, 1);
});

test("search uses eapi first and falls back to weapi", async () => {
  const first = makeTools({
    jar: {},
    routes: {
      "/eapi/cloudsearch/pc": (data) => {
        assert.equal(data.s, "晴天");
        return { code: 200, result: { songCount: 1, songs: [SONG(186016, "晴天")] } };
      },
    },
  });
  const result = await callTool(first.tools, "netease_search", { keywords: "晴天", limit: 3 });
  assert.equal(result.data.ok, true);
  assert.equal(result.data.total, 1);
  assert.equal(result.data.songs[0].artists, "周杰伦");
  assert.deepEqual(first.calls.map((call) => call.crypto), ["eapi"]);

  const fallback = makeTools({
    jar: {},
    routes: {
      "/eapi/cloudsearch/pc": () => ({ code: 400, msg: "no eapi" }),
      "/weapi/search/get": (data) => {
        assert.equal(data.type, 1000);
        return {
          code: 200,
          result: { playlistCount: 1, playlists: [{ id: 7, name: "华语", creator: { userId: 2, nickname: "x" }, trackCount: 3 }] },
        };
      },
    },
  });
  const fallbackResult = await callTool(fallback.tools, "netease_search", {
    keywords: "华语",
    type: "playlist",
  });
  assert.equal(fallbackResult.data.playlists[0].name, "华语");
  assert.deepEqual(fallback.calls.map((call) => call.crypto), ["eapi", "weapi"]);
});

test("liked songs use the liked playlist order and include liked dates", async () => {
  const { tools, calls } = makeTools({
    jar: { MUSIC_U: "u" },
    routes: {
      "/weapi/w/nuser/account/get": () => setAccountResponse(42, "用户"),
      "/weapi/user/playlist": () => ({
        code: 200,
        playlist: [{ id: 5, specialType: 5, name: "我喜欢的音乐" }],
      }),
      "/weapi/v6/playlist/detail": () => ({
        code: 200,
        playlist: {
          id: 5,
          trackIds: [
            { id: 2, at: 1700000000000 },
            { id: 1, at: 1600000000000 },
          ],
        },
      }),
      "/weapi/v3/song/detail": (data) => ({
        code: 200,
        songs: JSON.parse(data.c).map((item) => SONG(item.id, `歌曲${item.id}`)),
        privileges: [{ id: 1, st: 0 }, { id: 2, st: -200 }],
      }),
    },
  });
  const result = await callTool(tools, "netease_get_liked_songs", { limit: 10 });
  assert.equal(result.data.total, 2);
  assert.equal(result.data.order, "最近喜欢的在前");
  assert.deepEqual(
    result.data.songs.map((song) => [song.id, song.liked_at]),
    [
      [2, "2023-11-14"],
      [1, "2020-09-13"],
    ],
  );
  assert.equal(result.data.songs[0].unavailable, true);
  assert.ok(
    calls
      .filter((call) => call.path === "/weapi/user/playlist")
      .every((call) => call.data.uid === 42),
  );
});

test("liking a song requires login and calls radio/like", async () => {
  const notLogged = makeTools({ jar: {}, routes: {} });
  const denied = await callTool(notLogged.tools, "netease_like_song", { id: 1 });
  assert.equal(denied.result.isError, true);
  assert.equal(denied.data.error.code, 301);

  const { tools, calls } = makeTools({
    jar: { MUSIC_U: "u" },
    routes: {
      "/weapi/w/nuser/account/get": () => setAccountResponse(42, "用户"),
      "/weapi/radio/like": (data) => {
        assert.equal(data.trackId, 186016);
        assert.equal(data.like, false);
        return { code: 200 };
      },
    },
  });
  const result = await callTool(tools, "netease_like_song", { id: 186016, like: false });
  assert.equal(result.data.liked, false);
  assert.equal(calls.at(-1).path, "/weapi/radio/like");
});

test("create and update playlist call NetEase endpoints with validation", async () => {
  const { tools, calls } = makeTools({
    jar: { MUSIC_U: "u" },
    routes: {
      "/weapi/w/nuser/account/get": () => setAccountResponse(42, "用户"),
      "/weapi/playlist/create": (data) => {
        assert.equal(data.name, "雨天");
        assert.equal(data.privacy, "10");
        return { code: 200, id: 777 };
      },
      "/weapi/playlist/update/name": (data) => {
        assert.equal(data.id, 777);
        assert.equal(data.name, "雨天 2");
        return { code: 200 };
      },
      "/weapi/playlist/desc/update": (data) => {
        assert.equal(data.id, 777);
        assert.equal(data.desc, "新的简介");
        return { code: 200 };
      },
    },
  });

  const created = await callTool(tools, "netease_create_playlist", { name: "雨天", private: true });
  assert.equal(created.data.playlist.id, 777);
  assert.equal(created.data.playlist.privacy, "私密");

  const invalid = await callTool(tools, "netease_update_playlist", { id: 777 });
  assert.equal(invalid.result.isError, true);
  assert.equal(invalid.data.error.code, "INVALID_ARGUMENT");

  const updated = await callTool(tools, "netease_update_playlist", {
    id: 777,
    name: "雨天 2",
    description: "新的简介",
  });
  assert.deepEqual(updated.data.updated, { name: "雨天 2", description: "新的简介" });
  assert.equal(calls.filter((call) => call.path.includes("update")).length, 2);
});

test("deleting a playlist requires explicit confirmation and blocks liked list", async (t) => {
  const home = tempHome();
  t.after(() => fs.rmSync(home, { recursive: true, force: true }));
  const { tools } = makeTools({
    jar: { MUSIC_U: "u" },
    home,
    cookieFile: path.join(home, "cookie.json"),
    routes: {
      "/weapi/w/nuser/account/get": () => setAccountResponse(42, "用户"),
      "/weapi/user/playlist": () => ({
        code: 200,
        playlist: [
          { id: 5, specialType: 5, creator: { userId: 42 } },
          { id: 8, creator: { userId: 42 } },
          { id: 9, creator: { userId: 7 } },
        ],
      }),
      "/weapi/playlist/remove": (data) => {
        assert.equal(data.ids, "[8]");
        return { code: 200 };
      },
    },
  });

  const denied = await callTool(tools, "netease_delete_playlist", { id: 8 });
  assert.equal(denied.result.isError, true);
  assert.equal(denied.data.error.code, "CONFIRMATION_REQUIRED");

  const liked = await callTool(tools, "netease_delete_playlist", { id: 5, confirm: true });
  assert.equal(liked.result.isError, true);

  const notOwned = await callTool(tools, "netease_delete_playlist", { id: 9, confirm: true });
  assert.equal(notOwned.result.isError, true);

  const deleted = await callTool(tools, "netease_delete_playlist", { id: 8, confirm: true });
  assert.equal(deleted.data.success, true);
});

test("playlist track updates retry code 512 with duplicated IDs", async () => {
  const sent = [];
  const { tools } = makeTools({
    jar: { MUSIC_U: "u" },
    routes: {
      "/weapi/w/nuser/account/get": () => setAccountResponse(42, "用户"),
      "/weapi/playlist/manipulate/tracks": (data) => {
        sent.push(JSON.parse(data.trackIds));
        assert.equal(data.op, "add");
        assert.equal(data.pid, 777);
        return sent.length === 1 ? { code: 512, msg: "retry" } : { code: 200 };
      },
    },
  });
  const result = await callTool(tools, "netease_update_playlist_tracks", {
    playlist_id: 777,
    song_ids: [1, 2],
  });
  assert.equal(result.data.success, true);
  assert.deepEqual(sent, [["1", "2"], ["1", "2", "1", "2"]]);
  assert.equal(result.data.count, 2);
});

test("artist follow, followed list, and daily sign-in work", async () => {
  const { tools, calls } = makeTools({
    jar: { MUSIC_U: "u" },
    routes: {
      "/weapi/w/nuser/account/get": () => setAccountResponse(42, "用户"),
      "/weapi/artist/sub": (data) => {
        assert.equal(data.artistId, 6452);
        return { code: 200 };
      },
      "/weapi/artist/sublist": () => ({
        code: 200,
        count: 1,
        data: [{ id: 6452, name: "周杰伦", albumSize: 30, musicSize: 200 }],
      }),
      "/weapi/point/dailyTask": (data) => {
        assert.equal(data.type, 0);
        return { android: { code: 200, point: 3 }, web: { code: 200, point: 2 } };
      },
    },
  });
  const follow = await callTool(tools, "netease_follow_artist", { id: 6452 });
  assert.equal(follow.data.followed, true);

  const followed = await callTool(tools, "netease_get_followed_artists", {});
  assert.equal(followed.data.total, 1);
  assert.equal(followed.data.artists[0].name, "周杰伦");

  const signin = await callTool(tools, "netease_daily_signin", {});
  assert.equal(signin.data.success, true);
  assert.equal(signin.data.points, 3);
  assert.ok(calls.some((call) => call.path === "/weapi/point/dailyTask"));
});

test("invalid arguments produce tool errors instead of protocol errors", async () => {
  const { tools } = makeTools({ jar: {} });
  const missing = await callTool(tools, "netease_get_song", { ids: [] });
  assert.equal(missing.result.isError, true);
  assert.equal(missing.data.error.code, "INVALID_ARGUMENT");
  const wrongType = await callTool(tools, "netease_search", { keywords: 123 });
  assert.equal(wrongType.result.isError, true);
  const unknown = await callTool(tools, "netease_does_not_exist", {});
  assert.equal(unknown.result.isError, true);
});
