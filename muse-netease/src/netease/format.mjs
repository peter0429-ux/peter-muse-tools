/**
 * Convert NetEase's large API payloads into compact, model-friendly objects.
 */

const WEB = "https://music.163.com/#";

function compact(object) {
  const output = {};
  for (const [key, value] of Object.entries(object)) {
    if (value === undefined || value === null || value === "") continue;
    if (Array.isArray(value) && value.length === 0) continue;
    output[key] = value;
  }
  return output;
}

export function duration(milliseconds) {
  if (!milliseconds || milliseconds <= 0) return undefined;
  const total = Math.round(milliseconds / 1000);
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

export function date(milliseconds) {
  if (!milliseconds || milliseconds <= 0) return undefined;
  return new Date(milliseconds).toISOString().slice(0, 10);
}

/** Local time YYYY-MM-DD HH:mm. */
export function dateTime(milliseconds) {
  if (!milliseconds || milliseconds <= 0) return undefined;
  const value = new Date(milliseconds);
  const pad = (number) => String(number).padStart(2, "0");
  return `${value.getFullYear()}-${pad(value.getMonth() + 1)}-${pad(value.getDate())} ${pad(value.getHours())}:${pad(value.getMinutes())}`;
}

function feeLabel(fee) {
  if (fee === 1) return "VIP";
  if (fee === 4) return "付费专辑";
  return undefined;
}

export function song(raw, privilege) {
  if (!raw) return undefined;
  const artists = raw.ar ?? raw.artists ?? [];
  const album = raw.al ?? raw.album ?? {};
  const aliases = [...(raw.alia ?? raw.alias ?? []), ...(raw.tns ?? raw.transNames ?? [])].filter(Boolean);
  const priv = privilege ?? raw.privilege;
  return compact({
    id: raw.id,
    name: raw.name,
    artists: artists.map((artist) => artist.name).filter(Boolean).join(" / "),
    artist_ids: artists.map((artist) => artist.id).filter(Boolean),
    album: album.name,
    album_id: album.id || undefined,
    duration: duration(raw.dt ?? raw.duration),
    alias: aliases.length ? aliases.join(" / ") : undefined,
    fee: feeLabel(raw.fee),
    unavailable: priv && typeof priv.st === "number" && priv.st < 0 ? true : undefined,
    link: `${WEB}/song?id=${raw.id}`,
  });
}

export function songs(list, privileges) {
  const privilegeMap = new Map((privileges ?? []).map((privilege) => [privilege.id, privilege]));
  return (list ?? []).map((raw) => song(raw, privilegeMap.get(raw?.id)));
}

export function playlist(raw) {
  if (!raw) return undefined;
  return compact({
    id: raw.id,
    name: raw.name,
    creator: raw.creator?.nickname,
    creator_id: raw.creator?.userId ?? raw.userId,
    track_count: raw.trackCount,
    play_count: raw.playCount ?? raw.playcount,
    subscribed_count: raw.subscribedCount ?? raw.bookCount,
    tags: raw.tags,
    description: raw.description ? String(raw.description).slice(0, 500) : undefined,
    reason: raw.copywriter,
    privacy: raw.privacy === 10 ? "私密" : undefined,
    special: raw.specialType === 5 ? "我喜欢的音乐" : undefined,
    updated: date(raw.trackUpdateTime ?? raw.updateTime),
    cover: raw.coverImgUrl ?? raw.picUrl,
    link: `${WEB}/playlist?id=${raw.id}`,
  });
}

export function album(raw) {
  if (!raw) return undefined;
  const artists = raw.artists?.length ? raw.artists : raw.artist ? [raw.artist] : [];
  return compact({
    id: raw.id,
    name: raw.name,
    artists: artists.map((artist) => artist.name).filter(Boolean).join(" / "),
    publish_date: date(raw.publishTime),
    size: raw.size,
    company: raw.company,
    type: raw.subType ?? raw.type,
    description: raw.description ? String(raw.description).slice(0, 800) : undefined,
    cover: raw.picUrl ?? raw.blurPicUrl,
    link: `${WEB}/album?id=${raw.id}`,
  });
}

export function artist(raw) {
  if (!raw) return undefined;
  const aliases = [...(raw.alias ?? []), ...(raw.trans ? [raw.trans] : [])].filter(Boolean);
  return compact({
    id: raw.id,
    name: raw.name,
    alias: aliases.length ? aliases.join(" / ") : undefined,
    album_count: raw.albumSize,
    song_count: raw.musicSize,
    mv_count: raw.mvSize,
    brief: raw.briefDesc ? String(raw.briefDesc).slice(0, 800) : undefined,
    avatar: raw.img1v1Url ?? raw.picUrl,
    link: `${WEB}/artist?id=${raw.id}`,
  });
}

export function user(raw) {
  if (!raw) return undefined;
  return compact({
    user_id: raw.userId,
    nickname: raw.nickname,
    signature: raw.signature,
    followers: raw.followeds,
    playlist_count: raw.playlistCount,
    vip: raw.vipType ? true : undefined,
    link: `${WEB}/user/home?id=${raw.userId}`,
  });
}

export function userProfile(data) {
  const profile = data?.profile;
  if (!profile) return undefined;
  const auth = (profile.allAuthTypes ?? []).map((item) => item?.desc).filter(Boolean);
  return compact({
    user_id: profile.userId,
    nickname: profile.nickname,
    signature: profile.signature ? String(profile.signature).trim() : undefined,
    level: data.level,
    listen_songs: data.listenSongs,
    followers: profile.followeds,
    following: profile.follows,
    playlist_count: profile.playlistCount,
    event_count: profile.eventCount,
    created: date(data.createTime ?? profile.createTime),
    vip: profile.vipType ? true : undefined,
    artist_id: profile.artistId || undefined,
    artist_name: profile.artistName || undefined,
    auth: auth.length ? auth.join(" / ") : undefined,
    avatar: profile.avatarUrl,
    link: `${WEB}/user/home?id=${profile.userId}`,
  });
}

export function podcast(raw) {
  if (!raw) return undefined;
  return compact({
    id: raw.id,
    name: raw.name,
    host: raw.dj?.nickname,
    category: raw.category,
    program_count: raw.programCount,
    subscribed_count: raw.subCount,
    description: raw.desc ? String(raw.desc).slice(0, 300) : undefined,
    link: `${WEB}/djradio?id=${raw.id}`,
  });
}

export function comment(raw) {
  return compact({
    user: raw.user?.nickname,
    content: raw.content,
    liked: raw.likedCount,
    time: raw.timeStr ?? date(raw.time),
    location: raw.ipLocation?.location,
    reply_to: raw.beReplied?.[0]?.content,
  });
}

/** Remove LRC timestamps and return plain lyric text. */
export function stripLrc(lrc) {
  if (!lrc) return undefined;
  const lines = lrc
    .split(/\r?\n/)
    .map((line) => line.replace(/\[[^\]]*\]/g, "").trim())
    .filter((line) => line && !/^\{.*\}$/.test(line));
  return lines.join("\n") || undefined;
}
