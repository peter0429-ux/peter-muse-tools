import fs from "node:fs";
import path from "node:path";
import { NeteaseError } from "../netease/client.mjs";
import { startQrLogin, waitForQrLogin } from "../netease/qr-login.mjs";
import * as F from "../netease/format.mjs";
import { qrToPng, qrToText } from "../netease/qr.mjs";

const READ = { readOnlyHint: true, openWorldHint: true };
const SEARCH_TYPES = {
  song: 1,
  album: 10,
  artist: 100,
  playlist: 1000,
  user: 1002,
  lyric: 1006,
  podcast: 1009,
};
const COMMENT_PREFIX = {
  song: "R_SO_4_",
  playlist: "A_PL_0_",
  album: "R_AL_3_",
  mv: "R_MV_5_",
};
const WRITE_TOOL_NAMES = new Set([
  "netease_like_song",
  "netease_create_playlist",
  "netease_update_playlist",
  "netease_delete_playlist",
  "netease_update_playlist_tracks",
  "netease_follow_artist",
  "netease_daily_signin",
]);

const BASE_INSTRUCTIONS = [
  "这是网易云音乐 (music.163.com) 的 MCP 连接器，工具名都以 netease_ 开头。",
  "先调用 netease_login_status。未登录时，调用 netease_login_qr_start，把二维码内容展示给用户，并让用户用网易云音乐 App 扫码、在手机上确认，然后调用 netease_login_qr_check。不要向用户索要 Cookie、MUSIC_U 或密码。",
  "登录成功后，用 netease_search 找到歌曲、歌手、歌单等数字 ID，再调用对应的 get_* 或写工具。",
  "写操作会真实修改用户的网易云账号：执行前必须用通俗语言向用户说明将修改什么并取得明确同意。netease_delete_playlist 需要用户确认后再传 confirm=true。",
  "批量添加或删除歌曲前，先确认歌单 ID 和歌曲 ID；不要猜测 ID，不要把一次失败当成功。",
  "所有工具只访问网易云音乐接口，并使用运行本工具的云电脑上保存的登录会话。不要在回复、日志或文件中输出登录 Cookie、token 或其他凭据。",
  "返回文本是 JSON。失败时读取 error.message 并告诉用户原因，不要编造完成结果。",
].join("\n");

const READ_ONLY_INSTRUCTIONS =
  "\n当前为只读模式：所有会修改网易云账号的工具已被禁用，只能查询。如果用户要求修改，请说明需要在服务主机取消只读模式并重启连接器。";

class ToolArgumentError extends Error {
  constructor(message, code = "INVALID_ARGUMENT") {
    super(message);
    this.name = "ToolArgumentError";
    this.code = code;
  }
}

function asArgs(raw) {
  if (raw === undefined || raw === null) return {};
  if (typeof raw !== "object" || Array.isArray(raw)) {
    throw new ToolArgumentError("工具参数必须是一个 JSON 对象。");
  }
  return raw;
}

function readString(args, name, { required = false, allowEmpty = false, max } = {}) {
  const value = args[name];
  if (value === undefined || value === null) {
    if (required) throw new ToolArgumentError(`缺少必填参数 "${name}"。`);
    return undefined;
  }
  if (typeof value !== "string") throw new ToolArgumentError(`参数 "${name}" 必须是字符串。`);
  if (!allowEmpty && value.trim() === "") {
    throw new ToolArgumentError(`参数 "${name}" 不能为空。`);
  }
  if (max !== undefined && value.length > max) {
    throw new ToolArgumentError(`参数 "${name}" 最长 ${max} 个字符。`);
  }
  return value;
}

function readInteger(args, name, { required = false, defaultValue, min, max } = {}) {
  const value = args[name];
  if (value === undefined || value === null) {
    if (required) throw new ToolArgumentError(`缺少必填参数 "${name}"。`);
    return defaultValue;
  }
  if (typeof value !== "number" && typeof value !== "string") {
    throw new ToolArgumentError(`参数 "${name}" 必须是整数。`);
  }
  const number = Number(value);
  if (!Number.isInteger(number)) throw new ToolArgumentError(`参数 "${name}" 必须是整数。`);
  if (min !== undefined && number < min) {
    throw new ToolArgumentError(`参数 "${name}" 必须大于等于 ${min}。`);
  }
  if (max !== undefined && number > max) {
    throw new ToolArgumentError(`参数 "${name}" 必须小于等于 ${max}。`);
  }
  return number;
}

function readId(args, name = "id") {
  return readInteger(args, name, { required: true, min: 1 });
}

function readIdArray(args, name, { maxItems }) {
  const value = args[name];
  if (!Array.isArray(value) || value.length === 0) {
    throw new ToolArgumentError(`参数 "${name}" 必须是非空整数数组。`);
  }
  if (value.length > maxItems) {
    throw new ToolArgumentError(`参数 "${name}" 最多 ${maxItems} 项。`);
  }
  return value.map((item) => {
    if (typeof item !== "number" && typeof item !== "string") {
      throw new ToolArgumentError(`参数 "${name}" 的每一项都必须是整数。`);
    }
    const number = Number(item);
    if (!Number.isInteger(number) || number < 1) {
      throw new ToolArgumentError(`参数 "${name}" 的每一项都必须是正整数。`);
    }
    return number;
  });
}

function readBoolean(args, name, { defaultValue } = {}) {
  const value = args[name];
  if (value === undefined || value === null) return defaultValue;
  if (typeof value !== "boolean") throw new ToolArgumentError(`参数 "${name}" 必须是布尔值。`);
  return value;
}

function readEnum(args, name, allowed, { defaultValue } = {}) {
  const value = args[name];
  if (value === undefined || value === null) return defaultValue;
  if (typeof value !== "string" || !allowed.includes(value)) {
    throw new ToolArgumentError(`参数 "${name}" 必须是以下之一：${allowed.join("、")}。`);
  }
  return value;
}

function success(payload) {
  return {
    content: [
      {
        type: "text",
        text: JSON.stringify({ ok: true, ...payload }, null, 2),
      },
    ],
  };
}

function failure(error) {
  const message =
    error instanceof Error ? error.message : typeof error === "string" ? error : "工具执行失败。";
  const code =
    error && typeof error === "object" && error.code !== undefined
      ? error.code
      : "TOOL_FAILED";
  return {
    isError: true,
    content: [
      {
        type: "text",
        text: JSON.stringify({ ok: false, error: { message, code } }, null, 2),
      },
    ],
  };
}

function agoText(milliseconds) {
  const minutes = Math.max(0, Math.round(milliseconds / 60000));
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.round(hours / 24)} 天前`;
}

const idSchema = (what) => ({
  type: "integer",
  minimum: 1,
  description: `${what} ID（数字）`,
});
const limitSchema = (defaultValue, maximum) => ({
  type: "integer",
  minimum: 1,
  maximum,
  default: defaultValue,
  description: `返回条数，默认 ${defaultValue}，最多 ${maximum}`,
});
const offsetSchema = {
  type: "integer",
  minimum: 0,
  default: 0,
  description: "分页偏移量，默认 0",
};
const uidSchema = {
  type: "integer",
  minimum: 1,
  description: "用户 ID；不填则为当前登录用户",
};

export function createNeteaseTools({ client, home, qrImagePath, readOnly = false } = {}) {
  const definitions = [];
  const handlers = new Map();

  function register(definition, handler) {
    definitions.push(definition);
    handlers.set(definition.name, handler);
  }

  async function songDetails(ids) {
    if (ids.length === 0) return [];
    const output = [];
    for (let index = 0; index < ids.length; index += 500) {
      const chunk = ids.slice(index, index + 500);
      const { body } = await client.request(
        "/api/v3/song/detail",
        { c: JSON.stringify(chunk.map((id) => ({ id }))) },
        { fallback: "eapi" },
      );
      output.push(...F.songs(body.songs, body.privileges));
    }
    const byId = new Map(output.map((item) => [item.id, item]));
    return ids.map((id) => byId.get(id)).filter(Boolean);
  }

  async function resolveUid(uid) {
    return uid ?? (await client.myUid());
  }

  // ------------------------------------------------------------------ public discovery

  register(
    {
      name: "netease_search",
      title: "搜索网易云音乐",
      description: "搜索歌曲、专辑、歌手、歌单、用户、按歌词搜歌或播客。无需登录，但先登录可提高命中率并用于后续账号操作。",
      inputSchema: {
        type: "object",
        properties: {
          keywords: { type: "string", minLength: 1, description: "搜索关键词，例如“晴天 周杰伦”" },
          type: {
            type: "string",
            enum: Object.keys(SEARCH_TYPES),
            default: "song",
            description: "song 歌曲 / album 专辑 / artist 歌手 / playlist 歌单 / user 用户 / lyric 按歌词搜歌 / podcast 播客",
          },
          limit: limitSchema(10, 50),
          offset: offsetSchema,
        },
        required: ["keywords"],
        additionalProperties: false,
      },
      annotations: { title: "搜索网易云音乐", ...READ },
    },
    async (args) => {
      const keywords = readString(args, "keywords", { required: true });
      const type = readEnum(args, "type", Object.keys(SEARCH_TYPES), { defaultValue: "song" });
      const limit = readInteger(args, "limit", { defaultValue: 10, min: 1, max: 50 });
      const offset = readInteger(args, "offset", { defaultValue: 0, min: 0 });
      const data = { s: keywords, type: SEARCH_TYPES[type], limit, offset, total: true };

      let body;
      try {
        ({ body } = await client.request("/api/cloudsearch/pc", data, { crypto: "eapi" }));
      } catch (error) {
        if (error instanceof NeteaseError && error.code === -1) throw error;
      }
      const hasResult = body?.result && typeof body.result === "object";
      if (!hasResult) {
        ({ body } = await client.request("/api/search/get", data));
      }
      const result = body?.result ?? {};

      if (type === "song") return { type, total: result.songCount, songs: F.songs(result.songs) };
      if (type === "lyric") {
        return {
          type,
          total: result.songCount,
          songs: (result.songs ?? []).map((raw) => ({
            ...F.song(raw),
            matched_lyric: Array.isArray(raw.lyrics)
              ? raw.lyrics.slice(0, 4).join(" ")
              : raw.lyrics?.txt?.slice(0, 200),
          })),
        };
      }
      if (type === "album") {
        return { type, total: result.albumCount, albums: (result.albums ?? []).map(F.album) };
      }
      if (type === "artist") {
        return { type, total: result.artistCount, artists: (result.artists ?? []).map(F.artist) };
      }
      if (type === "playlist") {
        return { type, total: result.playlistCount, playlists: (result.playlists ?? []).map(F.playlist) };
      }
      if (type === "user") {
        return { type, total: result.userprofileCount, users: (result.userprofiles ?? []).map(F.user) };
      }
      return { type, total: result.djRadiosCount, podcasts: (result.djRadios ?? []).map(F.podcast) };
    },
  );

  register(
    {
      name: "netease_get_song",
      title: "歌曲详情",
      description: "根据歌曲 ID 批量获取歌曲信息（歌名、歌手、专辑、时长、是否 VIP）。",
      inputSchema: {
        type: "object",
        properties: {
          ids: {
            type: "array",
            minItems: 1,
            maxItems: 200,
            items: { type: "integer", minimum: 1 },
            description: "歌曲 ID 列表，最多 200 个",
          },
        },
        required: ["ids"],
        additionalProperties: false,
      },
      annotations: { title: "歌曲详情", ...READ },
    },
    async (args) => ({ songs: await songDetails(readIdArray(args, "ids", { maxItems: 200 })) }),
  );

  register(
    {
      name: "netease_get_lyrics",
      title: "获取歌词",
      description: "获取歌曲歌词，包括原文、中文翻译和罗马音（如果有）。回复用户时不要整段输出受版权保护的歌词，引用一两句或概括内容即可。",
      inputSchema: {
        type: "object",
        properties: {
          id: idSchema("歌曲"),
          with_timestamps: {
            type: "boolean",
            default: false,
            description: "是否保留 LRC 时间轴 [mm:ss.xx]，默认 false 只返回纯文本",
          },
        },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: { title: "获取歌词", ...READ },
    },
    async (args) => {
      const id = readId(args);
      const withTimestamps = readBoolean(args, "with_timestamps", { defaultValue: false });
      const { body } = await client.request(
        "/api/song/lyric",
        { id, tv: -1, lv: -1, rv: -1, kv: -1 },
        { fallback: "eapi" },
      );
      if (body.nolyric || body.pureMusic) return { id, instrumental: true, message: "纯音乐，没有歌词" };
      if (body.uncollected) return { id, message: "暂时没有收录歌词" };
      const pick = (lyric) => (withTimestamps ? lyric || undefined : F.stripLrc(lyric));
      return {
        id,
        lyric: pick(body.lrc?.lyric),
        translation: pick(body.tlyric?.lyric),
        romaji: pick(body.romalrc?.lyric),
        lyricist: body.lyricUser?.nickname,
      };
    },
  );

  register(
    {
      name: "netease_get_playlist",
      title: "歌单详情",
      description: "获取歌单信息和其中的歌曲（支持分页）。排行榜也可以用这个工具查看。",
      inputSchema: {
        type: "object",
        properties: {
          id: idSchema("歌单"),
          limit: limitSchema(50, 500),
          offset: offsetSchema,
        },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: { title: "歌单详情", ...READ },
    },
    async (args) => {
      const id = readId(args);
      const limit = readInteger(args, "limit", { defaultValue: 50, min: 1, max: 500 });
      const offset = readInteger(args, "offset", { defaultValue: 0, min: 0 });
      const { body } = await client.request(
        "/api/v6/playlist/detail",
        { id, n: 100000, s: 8 },
        { fallback: "eapi" },
      );
      const playlist = body.playlist;
      if (!playlist) throw new NeteaseError("歌单不存在或无权查看。", 404, body);
      const allIds = (playlist.trackIds ?? []).map((track) => track.id);
      const pageIds = allIds.slice(offset, offset + limit);
      const tracks = pageIds.length
        ? await songDetails(pageIds)
        : F.songs(playlist.tracks?.slice(offset, offset + limit));
      const total = allIds.length || playlist.trackCount || 0;
      return {
        playlist: F.playlist(playlist),
        total_tracks: total,
        offset,
        tracks,
        has_more: offset + limit < total,
      };
    },
  );

  register(
    {
      name: "netease_get_album",
      title: "专辑详情",
      description: "获取专辑信息和曲目列表。",
      inputSchema: {
        type: "object",
        properties: { id: idSchema("专辑") },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: { title: "专辑详情", ...READ },
    },
    async (args) => {
      const id = readId(args);
      const { body } = await client.request(`/api/v1/album/${id}`, {});
      return { album: F.album(body.album), songs: F.songs(body.songs) };
    },
  );

  register(
    {
      name: "netease_get_artist",
      title: "歌手详情",
      description: "获取歌手简介和热门歌曲，可选附带专辑列表。",
      inputSchema: {
        type: "object",
        properties: {
          id: idSchema("歌手"),
          top_songs: limitSchema(20, 50),
          include_albums: {
            type: "boolean",
            default: false,
            description: "是否同时返回专辑列表",
          },
          album_limit: limitSchema(20, 100),
          album_offset: offsetSchema,
        },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: { title: "歌手详情", ...READ },
    },
    async (args) => {
      const id = readId(args);
      const topSongs = readInteger(args, "top_songs", { defaultValue: 20, min: 1, max: 50 });
      const includeAlbums = readBoolean(args, "include_albums", { defaultValue: false });
      const albumLimit = readInteger(args, "album_limit", { defaultValue: 20, min: 1, max: 100 });
      const albumOffset = readInteger(args, "album_offset", { defaultValue: 0, min: 0 });
      const { body } = await client.request(`/api/v1/artist/${id}`, {});
      const result = {
        artist: F.artist(body.artist),
        hot_songs: F.songs((body.hotSongs ?? []).slice(0, topSongs)),
      };
      if (includeAlbums) {
        const { body: albumBody } = await client.request(`/api/artist/albums/${id}`, {
          limit: albumLimit,
          offset: albumOffset,
          total: true,
        });
        result.albums = (albumBody.hotAlbums ?? []).map(F.album);
        result.has_more_albums = Boolean(albumBody.more);
      }
      return result;
    },
  );

  register(
    {
      name: "netease_get_toplists",
      title: "排行榜列表",
      description: "获取网易云官方排行榜（飙升榜、新歌榜、热歌榜、原创榜等）。用 netease_get_playlist 查看某个榜单的歌曲。",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: { title: "排行榜列表", ...READ },
    },
    async () => {
      const { body } = await client.request("/api/toplist", {}, { fallback: "eapi" });
      return {
        toplists: (body.list ?? []).map((item) => ({
          id: item.id,
          name: item.name,
          update_frequency: item.updateFrequency,
          updated: F.date(item.updateTime),
          description: item.description ? String(item.description).slice(0, 120) : undefined,
        })),
      };
    },
  );

  register(
    {
      name: "netease_get_comments",
      title: "评论",
      description: "获取歌曲、歌单、专辑或 MV 的评论。第一页会附带热门评论。",
      inputSchema: {
        type: "object",
        properties: {
          id: idSchema("资源"),
          resource_type: {
            type: "string",
            enum: Object.keys(COMMENT_PREFIX),
            default: "song",
            description: "资源类型，默认 song",
          },
          limit: limitSchema(20, 100),
          offset: offsetSchema,
        },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: { title: "评论", ...READ },
    },
    async (args) => {
      const id = readId(args);
      const resourceType = readEnum(args, "resource_type", Object.keys(COMMENT_PREFIX), {
        defaultValue: "song",
      });
      const limit = readInteger(args, "limit", { defaultValue: 20, min: 1, max: 100 });
      const offset = readInteger(args, "offset", { defaultValue: 0, min: 0 });
      const { body } = await client.request(
        `/api/v1/resource/comments/${COMMENT_PREFIX[resourceType]}${id}`,
        { rid: id, limit, offset, beforeTime: 0 },
      );
      return {
        total: body.total,
        hot_comments: offset === 0 ? (body.hotComments ?? []).map(F.comment) : undefined,
        comments: (body.comments ?? []).map(F.comment),
        has_more: Boolean(body.more),
      };
    },
  );

  register(
    {
      name: "netease_get_similar_songs",
      title: "相似歌曲",
      description: "根据一首歌获取网易云推荐的相似歌曲。",
      inputSchema: {
        type: "object",
        properties: { id: idSchema("歌曲"), limit: limitSchema(20, 50) },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: { title: "相似歌曲", ...READ },
    },
    async (args) => {
      const id = readId(args);
      const limit = readInteger(args, "limit", { defaultValue: 20, min: 1, max: 50 });
      const { body } = await client.request("/api/v1/discovery/simiSong", {
        songid: id,
        limit,
        offset: 0,
      });
      return { songs: F.songs(body.songs) };
    },
  );

  register(
    {
      name: "netease_get_highquality_playlists",
      title: "精品歌单",
      description: "按风格或场景标签获取网易云官方精品歌单（如 全部、华语、欧美、日语、电子、轻音乐、ACG、怀旧、夜晚、学习）。设置 list_tags=true 可查看所有可用标签。",
      inputSchema: {
        type: "object",
        properties: {
          cat: { type: "string", minLength: 1, default: "全部", description: "精品歌单标签，默认 全部" },
          limit: limitSchema(20, 100),
          before: {
            type: "integer",
            minimum: 0,
            default: 0,
            description: "分页游标：传入上次返回的 lasttime 获取下一页，默认 0",
          },
          list_tags: {
            type: "boolean",
            default: false,
            description: "设为 true 时仅返回全部可用的精品歌单标签列表",
          },
        },
        additionalProperties: false,
      },
      annotations: { title: "精品歌单", ...READ },
    },
    async (args) => {
      const cat = readString(args, "cat", { allowEmpty: false }) ?? "全部";
      const limit = readInteger(args, "limit", { defaultValue: 20, min: 1, max: 100 });
      const before = readInteger(args, "before", { defaultValue: 0, min: 0 });
      const listTags = readBoolean(args, "list_tags", { defaultValue: false });
      if (listTags) {
        const { body } = await client.request("/api/playlist/highquality/tags", {}, { fallback: "eapi" });
        return { tags: (body.tags ?? []).map((tag) => ({ name: tag.name, category: tag.category })) };
      }
      const { body } = await client.request(
        "/api/playlist/highquality/list",
        { cat, limit, lasttime: before, total: true },
        { fallback: "eapi" },
      );
      return {
        cat,
        total: body.total,
        has_more: Boolean(body.more),
        lasttime: body.lasttime,
        playlists: (body.playlists ?? []).map(F.playlist),
      };
    },
  );

  // ------------------------------------------------------------------ login

  register(
    {
      name: "netease_login_qr_start",
      title: "扫码登录：生成二维码",
      description: "生成网易云音乐登录二维码。把返回的图片展示给用户，或把 qr_text 放入代码块，并让用户用网易云音乐 App 扫码、在手机上确认。然后调用 netease_login_qr_check。二维码约 5 分钟过期。",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: {
        title: "扫码登录：生成二维码",
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async () => {
      const envCookieName = client.cookieSource === "env" ? client.cookieEnvName : undefined;
      const result = await startQrLogin(client);
      const png = qrToPng(result.qrUrl);
      const imagePath = qrImagePath || (home ? path.join(home, "login-qr.png") : null);
      let savedPath;
      if (imagePath) {
        try {
          fs.mkdirSync(path.dirname(imagePath), { recursive: true, mode: 0o700 });
          fs.writeFileSync(imagePath, png, { mode: 0o600 });
          try {
            fs.chmodSync(imagePath, 0o600);
          } catch {
            // Best-effort.
          }
          savedPath = imagePath;
        } catch {
          savedPath = undefined;
        }
      }

      const metadata = {
        ok: true,
        login_key: result.loginKey,
        login_mode: result.mode,
        qr_url: result.qrUrl,
        qr_image_path: savedPath,
        qr_text: qrToText(result.qrUrl),
        qr_text_note: "qr_text 适用于深色背景；若二维码看不清，请在云电脑上运行 muse-netease login。",
        env_cookie_override: envCookieName,
        env_cookie_note: envCookieName
          ? `环境变量 ${envCookieName} 会优先于 cookie 文件，重启后可能覆盖本次扫码登录；要长期切换账号请更新或移除该环境变量。`
          : undefined,
        expires_in_seconds: 300,
        next_step:
          "请用户打开网易云音乐 App → 扫一扫，扫码后在手机上点“确认登录”，然后调用 netease_login_qr_check（传入 login_key）。",
      };

      return {
        content: [
          { type: "image", data: png.toString("base64"), mimeType: "image/png" },
          { type: "text", text: JSON.stringify(metadata, null, 2) },
        ],
      };
    },
  );

  register(
    {
      name: "netease_login_qr_check",
      title: "扫码登录：检查状态",
      description: "检查二维码登录状态。可设置 wait_seconds 在服务器端等待用户扫码（每 2 秒轮询一次）。登录成功后会自动保存登录状态。",
      inputSchema: {
        type: "object",
        properties: {
          login_key: { type: "string", minLength: 3, description: "netease_login_qr_start 返回的 login_key" },
          wait_seconds: {
            type: "integer",
            minimum: 0,
            maximum: 50,
            default: 25,
            description: "最多等待多少秒，默认 25",
          },
        },
        required: ["login_key"],
        additionalProperties: false,
      },
      annotations: {
        title: "扫码登录：检查状态",
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async (args) => {
      const loginKey = readString(args, "login_key", { required: true });
      const waitSeconds = readInteger(args, "wait_seconds", { defaultValue: 25, min: 0, max: 50 });
      const result = await waitForQrLogin(client, loginKey, { waitSeconds });
      return result;
    },
  );

  register(
    {
      name: "netease_login_status",
      title: "登录状态",
      description: "查看当前是否已登录网易云音乐，以及登录账号的基本信息。",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: { title: "登录状态", ...READ },
    },
    async () => {
      if (!client.loggedIn) {
        return {
          logged_in: false,
          hint: "未登录。调用 netease_login_qr_start 扫码登录，或在服务主机设置 MUSE_NETEASE_COOKIE。",
        };
      }
      let body;
      try {
        body = await client.requestAccount();
      } catch (error) {
        if (error instanceof NeteaseError && (error.code === 301 || error.code === 302)) {
          return {
            logged_in: false,
            hint: "登录已失效，请重新扫码登录。",
          };
        }
        throw error;
      }
      if (!body?.profile) {
        return {
          logged_in: false,
          hint: "登录已失效，请重新扫码登录。",
        };
      }
      return {
        logged_in: true,
        cookie_source: client.cookieSource,
        ...(client.cookieSource === "env" && client.cookieEnvName
          ? { cookie_env: client.cookieEnvName }
          : {}),
        ...F.user(body.profile),
        user_id: body.account?.id ?? body.profile.userId,
        vip: Boolean(body.account?.vipType || body.profile?.vipType),
      };
    },
  );

  register(
    {
      name: "netease_logout",
      title: "退出登录",
      description: "清除本连接器保存的网易云登录状态。不会在网易云账号上退出其他设备。",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: {
        title: "退出登录",
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: true,
        openWorldHint: false,
      },
    },
    async () => {
      const fromEnv = client.cookieSource === "env";
      const envName = client.cookieEnvName;
      client.logout();
      return {
        message: "已清除本连接器保存的登录状态。",
        note: fromEnv
          ? `Cookie 来自环境变量 ${envName || "MUSE_NETEASE_COOKIE"}，服务和重启后会重新生效；如需彻底退出请删除该配置。`
          : undefined,
      };
    },
  );

  // ------------------------------------------------------------------ account reads

  register(
    {
      name: "netease_get_user_playlists",
      title: "用户歌单",
      description: "获取用户创建和收藏的歌单（默认当前登录用户；他人的公开歌单也可以查）。",
      inputSchema: {
        type: "object",
        properties: {
          uid: uidSchema,
          limit: limitSchema(30, 100),
          offset: offsetSchema,
        },
        additionalProperties: false,
      },
      annotations: { title: "用户歌单", ...READ },
    },
    async (args) => {
      const uid = readInteger(args, "uid", { min: 1 });
      const limit = readInteger(args, "limit", { defaultValue: 30, min: 1, max: 100 });
      const offset = readInteger(args, "offset", { defaultValue: 0, min: 0 });
      const userId = await resolveUid(uid);
      const { body } = await client.request("/api/user/playlist", {
        uid: userId,
        limit,
        offset,
        includeVideo: true,
      });
      return {
        uid: userId,
        playlists: (body.playlist ?? []).map((playlist) => ({
          ...F.playlist(playlist),
          owned: playlist.creator?.userId === userId || playlist.userId === userId,
        })),
        has_more: Boolean(body.more),
      };
    },
  );

  register(
    {
      name: "netease_get_user_profile",
      title: "用户主页详情",
      description: "获取用户的个人主页信息（昵称、签名、等级、累计听歌数、粉丝/关注数、认证与音乐人信息）。不传 uid 时查询当前登录用户。",
      inputSchema: {
        type: "object",
        properties: { uid: uidSchema },
        additionalProperties: false,
      },
      annotations: { title: "用户主页详情", ...READ },
    },
    async (args) => {
      const uid = readInteger(args, "uid", { min: 1 });
      const userId = await resolveUid(uid);
      const { body } = await client.request(`/api/v1/user/detail/${userId}`, {}, { fallback: "eapi" });
      const profile = F.userProfile(body);
      if (!profile) throw new NeteaseError(`未找到用户（ID: ${userId}）。`, 404, body);
      return { user: profile };
    },
  );

  register(
    {
      name: "netease_get_liked_songs",
      title: "我喜欢的音乐",
      description: "获取用户“喜欢”的歌曲（默认当前登录用户），顺序与 App 的“我喜欢的音乐”一致：最近喜欢的在前，并附带喜欢的日期。",
      inputSchema: {
        type: "object",
        properties: {
          uid: uidSchema,
          limit: limitSchema(50, 500),
          offset: offsetSchema,
        },
        additionalProperties: false,
      },
      annotations: { title: "我喜欢的音乐", ...READ },
    },
    async (args) => {
      const uid = readInteger(args, "uid", { min: 1 });
      const limit = readInteger(args, "limit", { defaultValue: 50, min: 1, max: 500 });
      const offset = readInteger(args, "offset", { defaultValue: 0, min: 0 });
      const userId = await resolveUid(uid);

      let ordered;
      try {
        const { body: playlistBody } = await client.request("/api/user/playlist", {
          uid: userId,
          limit: 100,
          offset: 0,
          includeVideo: true,
        });
        const likedPlaylist = (playlistBody.playlist ?? []).find((item) => item.specialType === 5);
        if (likedPlaylist) {
          const { body } = await client.request(
            "/api/v6/playlist/detail",
            { id: likedPlaylist.id, n: 100000, s: 8 },
            { fallback: "eapi" },
          );
          if (Array.isArray(body.playlist?.trackIds)) ordered = body.playlist.trackIds;
        }
      } catch (error) {
        if (error instanceof NeteaseError && (error.code === -1 || error.code === 301 || error.code === 302)) {
          throw error;
        }
      }
      if (!ordered) {
        const { body } = await client.request(
          "/api/song/like/get",
          { uid: userId },
          { fallback: "eapi" },
        );
        ordered = (body.ids ?? []).map((id) => ({ id }));
      }

      const all = ordered ?? [];
      const page = all.slice(offset, offset + limit);
      const likedAt = new Map(page.map((track) => [track.id, F.date(track.at)]));
      const songs = (await songDetails(page.map((track) => track.id))).map((song) => ({
        ...song,
        liked_at: likedAt.get(song.id),
      }));
      return {
        total: all.length,
        offset,
        order: all.some((track) => track.at) ? "最近喜欢的在前" : "顺序未知",
        songs,
        has_more: offset + limit < all.length,
      };
    },
  );

  register(
    {
      name: "netease_get_daily_recommendations",
      title: "每日推荐",
      description: "获取当前登录用户的每日推荐歌曲（需要登录）。",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: { title: "每日推荐", ...READ },
    },
    async () => {
      await client.myUid();
      const { body } = await client.request("/api/v3/discovery/recommend/songs", {});
      const reasons = new Map(
        (body.data?.recommendReasons ?? []).map((reason) => [reason.songId, reason.reason]),
      );
      return {
        songs: (body.data?.dailySongs ?? []).map((song) => ({
          ...F.song(song),
          reason: reasons.get(song.id) ?? song.reason,
        })),
      };
    },
  );

  register(
    {
      name: "netease_get_recommended_playlists",
      title: "推荐歌单",
      description: "获取为当前登录用户推荐的歌单（需要登录）。",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: { title: "推荐歌单", ...READ },
    },
    async () => {
      await client.myUid();
      const { body } = await client.request("/api/v1/discovery/recommend/resource", {});
      return { playlists: (body.recommend ?? []).map(F.playlist) };
    },
  );

  register(
    {
      name: "netease_get_listening_history",
      title: "听歌排行",
      description: "获取用户的听歌排行（最近一周或所有时间）。他人的听歌排行可能因隐私设置不可见。",
      inputSchema: {
        type: "object",
        properties: {
          uid: uidSchema,
          period: {
            type: "string",
            enum: ["week", "all"],
            default: "week",
            description: "week 最近一周 / all 所有时间",
          },
          limit: limitSchema(30, 100),
        },
        additionalProperties: false,
      },
      annotations: { title: "听歌排行", ...READ },
    },
    async (args) => {
      const uid = readInteger(args, "uid", { min: 1 });
      const period = readEnum(args, "period", ["week", "all"], { defaultValue: "week" });
      const limit = readInteger(args, "limit", { defaultValue: 30, min: 1, max: 100 });
      const userId = await resolveUid(uid);
      const { body } = await client.request("/api/v1/play/record", {
        uid: userId,
        type: period === "week" ? 1 : 0,
      });
      const data = (period === "week" ? body.weekData : body.allData) ?? [];
      return {
        uid: userId,
        period,
        songs: data.slice(0, limit).map((record) => ({
          ...F.song(record.song),
          play_count: record.playCount,
          score: record.score,
        })),
      };
    },
  );

  register(
    {
      name: "netease_get_recent_plays",
      title: "最近播放",
      description: "获取当前登录用户最近播放的歌曲（所有设备，按时间倒序，通常有几分钟延迟），可回答“我刚才在听什么”。需要登录。",
      inputSchema: {
        type: "object",
        properties: { limit: limitSchema(10, 100) },
        additionalProperties: false,
      },
      annotations: { title: "最近播放", ...READ },
    },
    async (args) => {
      const limit = readInteger(args, "limit", { defaultValue: 10, min: 1, max: 100 });
      await client.myUid();
      const { body } = await client.request("/api/play-record/song/list", { limit });
      const now = Date.now();
      const list = (body.data?.list ?? []).slice(0, limit);
      return {
        note: "播放记录通常比实际播放晚几分钟；第一首可能就是正在播放的歌。",
        songs: list.map((item) => ({
          ...F.song(item.data),
          played_at: F.dateTime(item.playTime),
          ago: agoText(now - item.playTime),
        })),
      };
    },
  );

  register(
    {
      name: "netease_get_followed_artists",
      title: "关注的歌手",
      description: "列出当前登录用户关注的歌手。",
      inputSchema: {
        type: "object",
        properties: {
          limit: limitSchema(30, 100),
          offset: offsetSchema,
        },
        additionalProperties: false,
      },
      annotations: { title: "关注的歌手", ...READ },
    },
    async (args) => {
      const limit = readInteger(args, "limit", { defaultValue: 30, min: 1, max: 100 });
      const offset = readInteger(args, "offset", { defaultValue: 0, min: 0 });
      await client.myUid();
      const { body } = await client.request("/api/artist/sublist", {
        limit,
        offset,
        total: true,
      });
      return {
        total: body.count ?? body.total,
        artists: (body.data ?? []).map((item) => ({
          ...F.artist(item.artist ?? item),
          followed_at: F.date(item.followTime ?? item.time),
        })),
      };
    },
  );

  // ------------------------------------------------------------------ writes

  register(
    {
      name: "netease_like_song",
      title: "喜欢 / 取消喜欢",
      description: "把歌曲加入（或移出）当前用户的“我喜欢的音乐”。会修改真实账号，调用前先向用户确认。",
      inputSchema: {
        type: "object",
        properties: {
          id: idSchema("歌曲"),
          like: { type: "boolean", default: true, description: "true 喜欢，false 取消喜欢" },
        },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: {
        title: "喜欢 / 取消喜欢",
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async (args) => {
      const id = readId(args);
      const like = readBoolean(args, "like", { defaultValue: true });
      await client.myUid();
      await client.request("/api/radio/like", {
        alg: "itembased",
        trackId: id,
        like,
        time: "3",
      });
      return { success: true, id, liked: like };
    },
  );

  register(
    {
      name: "netease_create_playlist",
      title: "新建歌单",
      description: "在当前用户账号下新建一个歌单，返回歌单 ID。之后可用 netease_update_playlist_tracks 添加歌曲。会修改真实账号，调用前先向用户确认。",
      inputSchema: {
        type: "object",
        properties: {
          name: { type: "string", minLength: 1, maxLength: 40, description: "歌单名称" },
          private: { type: "boolean", default: false, description: "是否设为隐私歌单，默认公开" },
        },
        required: ["name"],
        additionalProperties: false,
      },
      annotations: {
        title: "新建歌单",
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async (args) => {
      const name = readString(args, "name", { required: true, max: 40 }).trim();
      const isPrivate = readBoolean(args, "private", { defaultValue: false });
      await client.myUid();
      const { body } = await client.request("/api/playlist/create", {
        name,
        privacy: isPrivate ? "10" : "0",
        type: "NORMAL",
      });
      const playlistId = body.id ?? body.playlist?.id;
      if (!playlistId) throw new NeteaseError("歌单已提交创建，但网易云没有返回歌单 ID。", 502, body);
      return {
        success: true,
        playlist: F.playlist({
          ...(body.playlist ?? {}),
          id: playlistId,
          name,
          privacy: isPrivate ? 10 : 0,
        }),
      };
    },
  );

  register(
    {
      name: "netease_update_playlist",
      title: "修改歌单名称/简介",
      description: "修改当前用户自己创建的某个歌单的名称和/或简介。不会修改公开/隐私状态。会修改真实账号，调用前先向用户确认。",
      inputSchema: {
        type: "object",
        properties: {
          id: idSchema("歌单"),
          name: { type: "string", minLength: 1, maxLength: 40, description: "新的歌单名称（可选）" },
          description: {
            type: "string",
            maxLength: 1000,
            description: "新的歌单简介（可选）；传空字符串可以清空简介",
          },
        },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: {
        title: "修改歌单名称/简介",
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async (args) => {
      const id = readId(args);
      const name = readString(args, "name", { max: 40 });
      const description = readString(args, "description", { allowEmpty: true, max: 1000 });
      if (name === undefined && description === undefined) {
        throw new ToolArgumentError("至少需要提供 name 或 description 之一。");
      }
      await client.myUid();
      const applied = [];
      try {
        if (name !== undefined) {
          await client.request("/api/playlist/update/name", { id, name: name.trim() });
          applied.push("name");
        }
        if (description !== undefined) {
          await client.request("/api/playlist/desc/update", { id, desc: description });
          applied.push("description");
        }
      } catch (error) {
        if (applied.length > 0 && error instanceof Error) {
          throw new NeteaseError(
            `${error.message}（已成功更新：${applied.join("、")}；后续字段未完成）`,
            error.code ?? 502,
            error.body,
          );
        }
        throw error;
      }
      return {
        success: true,
        id,
        updated: {
          ...(name !== undefined ? { name: name.trim() } : {}),
          ...(description !== undefined ? { description } : {}),
        },
      };
    },
  );

  register(
    {
      name: "netease_delete_playlist",
      title: "删除歌单",
      description: "删除当前用户自己创建的歌单。这是不可撤销操作，必须先征得用户明确同意，并传入 confirm=true。收藏的他人歌单和“我喜欢的音乐”不会被删除。",
      inputSchema: {
        type: "object",
        properties: {
          id: idSchema("歌单"),
          confirm: {
            type: "boolean",
            description: "仅在用户明确确认删除后传 true",
          },
        },
        required: ["id", "confirm"],
        additionalProperties: false,
      },
      annotations: {
        title: "删除歌单",
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true,
      },
    },
    async (args) => {
      const id = readId(args);
      if (args.confirm !== true) {
        throw new ToolArgumentError(
          "删除歌单不可撤销。请先向用户确认，再以 confirm=true 重新调用。",
          "CONFIRMATION_REQUIRED",
        );
      }
      const uid = await client.myUid();
      const { body } = await client.request("/api/user/playlist", {
        uid,
        limit: 100,
        offset: 0,
        includeVideo: true,
      });
      const target = (body.playlist ?? []).find((item) => Number(item.id) === id);
      if (target) {
        if (target.specialType === 5) {
          throw new NeteaseError("“我喜欢的音乐”不能通过删除歌单接口删除。", 400);
        }
        const owner = target.creator?.userId ?? target.userId;
        if (owner !== undefined && Number(owner) !== uid) {
          throw new NeteaseError("只能删除当前用户自己创建的歌单，不能删除收藏的他人歌单。", 403);
        }
      }
      await client.request("/api/playlist/remove", { ids: `[${id}]` });
      return { success: true, id, message: "歌单已删除。" };
    },
  );

  register(
    {
      name: "netease_update_playlist_tracks",
      title: "歌单增删歌曲",
      description: "向当前用户自己创建的歌单添加或移除歌曲。会修改真实账号，调用前先向用户确认；移除操作应先核对歌单和歌曲。",
      inputSchema: {
        type: "object",
        properties: {
          playlist_id: idSchema("歌单"),
          song_ids: {
            type: "array",
            minItems: 1,
            maxItems: 500,
            items: { type: "integer", minimum: 1 },
            description: "歌曲 ID 列表，最多 500 个",
          },
          op: { type: "string", enum: ["add", "remove"], default: "add", description: "add 添加 / remove 移除" },
        },
        required: ["playlist_id", "song_ids"],
        additionalProperties: false,
      },
      annotations: {
        title: "歌单增删歌曲",
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async (args) => {
      const playlistId = readId(args, "playlist_id");
      const songIds = readIdArray(args, "song_ids", { maxItems: 500 });
      const op = readEnum(args, "op", ["add", "remove"], { defaultValue: "add" });
      await client.myUid();
      const ids = songIds.map(String);
      const send = (trackIds, crypto) =>
        client.request(
          "/api/playlist/manipulate/tracks",
          {
            op: op === "add" ? "add" : "del",
            pid: playlistId,
            trackIds: JSON.stringify(trackIds),
            imme: "true",
          },
          { crypto },
        );
      const attempt = async (crypto) => {
        try {
          await send(ids, crypto);
        } catch (error) {
          if (error instanceof NeteaseError && error.code === 512) {
            await send([...ids, ...ids], crypto);
          } else {
            throw error;
          }
        }
      };
      try {
        await attempt("weapi");
      } catch (error) {
        if (!(error instanceof NeteaseError)) throw error;
        if (error.code === 502) {
          throw new NeteaseError("操作失败：歌曲可能已在歌单中，或歌单不属于当前用户。", 502, error.body);
        }
        if (error.code === -1 || error.code === 301 || error.code === 302) throw error;
        await attempt("eapi");
      }
      return { success: true, playlist_id: playlistId, op, count: ids.length };
    },
  );

  register(
    {
      name: "netease_follow_artist",
      title: "关注 / 取消关注歌手",
      description: "关注或取消关注一个歌手。会修改真实账号，调用前先向用户确认。",
      inputSchema: {
        type: "object",
        properties: {
          id: idSchema("歌手"),
          follow: { type: "boolean", default: true, description: "true 关注，false 取消关注" },
        },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: {
        title: "关注 / 取消关注歌手",
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async (args) => {
      const id = readId(args);
      const follow = readBoolean(args, "follow", { defaultValue: true });
      await client.myUid();
      await client.request(
        follow ? "/api/artist/sub" : "/api/artist/unsub",
        { artistId: id, artistIds: `[${id}]` },
      );
      return { success: true, id, followed: follow };
    },
  );

  register(
    {
      name: "netease_daily_signin",
      title: "每日签到",
      description: "为当前登录账号完成网易云每日签到（Android 入口 +3 经验，Web 入口 +2 经验）。重复签到不会重复加分。",
      inputSchema: {
        type: "object",
        properties: {
          type: {
            type: "string",
            enum: ["android", "web"],
            default: "android",
            description: "签到入口，默认 android",
          },
        },
        additionalProperties: false,
      },
      annotations: {
        title: "每日签到",
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: true,
      },
    },
    async (args) => {
      const type = readEnum(args, "type", ["android", "web"], { defaultValue: "android" });
      await client.myUid();
      const { body } = await client.request("/api/point/dailyTask", {
        type: type === "android" ? 0 : 1,
      });
      const platformKey = type === "android" ? "android" : "web";
      const result = body?.[platformKey] ?? body?.data ?? body ?? {};
      const code = result?.code;
      return {
        platform: type,
        already_signed: code === -2,
        success: code === 200,
        points: result?.point,
        message: result?.msg ?? result?.message,
        result,
      };
    },
  );

  const activeDefinitions = readOnly
    ? definitions.filter((definition) => !WRITE_TOOL_NAMES.has(definition.name))
    : definitions;
  if (readOnly) {
    for (const name of WRITE_TOOL_NAMES) handlers.delete(name);
  }

  async function callTool(name, rawArgs) {
    const handler = handlers.get(name);
    if (!handler) {
      return failure(new Error(`未知或已禁用的工具：${name}`));
    }
    try {
      const args = asArgs(rawArgs);
      const output = await handler(args);
      if (output && Array.isArray(output.content)) return output;
      return success(output);
    } catch (error) {
      return failure(error);
    }
  }

  return {
    definitions: activeDefinitions,
    callTool,
    instructions: BASE_INSTRUCTIONS + (readOnly ? READ_ONLY_INSTRUCTIONS : ""),
  };
}
