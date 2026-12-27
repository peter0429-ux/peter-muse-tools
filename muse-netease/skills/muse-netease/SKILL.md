---
name: muse-netease
description: 通过 muse-netease 连接器管理网易云音乐账号：查看登录状态、搜索、歌单、我喜欢的音乐、每日推荐、喜欢歌曲、新建/修改/删除歌单、关注歌手、每日签到。Use when the user wants to inspect or manage their NetEase Cloud Music account through the muse-netease connector.
---

# Muse 网易云账号管理

你有一个运行在云电脑上的 `muse-netease` MCP 连接器。它通过网易云音乐接口管理一个已登录的账号，运行时不使用浏览器。工具名都以 `netease_` 开头。

## 登录

1. 先调用 `netease_login_status`。
2. 如果 `logged_in=false`，调用 `netease_login_qr_start`，把二维码图片展示给用户；如果客户端无法显示图片，可以请用户在云电脑上运行 `muse-netease login`。
3. 用户用网易云音乐 App 确认后，调用 `netease_login_qr_check`，传入 `login_key`。可以重复调用，直到状态是 `success`。
4. 成功后再调用 `netease_login_status` 验证昵称和 UID。
5. 绝不要向用户索要 Cookie、`MUSIC_U`、密码或 token，也不要在回复中输出它们。

## 工具速查

- 搜索与发现：`netease_search`、`netease_get_song`、`netease_get_lyrics`、`netease_get_playlist`、`netease_get_album`、`netease_get_artist`、`netease_get_toplists`、`netease_get_comments`、`netease_get_similar_songs`、`netease_get_highquality_playlists`。
- 账号读取：`netease_get_user_playlists`、`netease_get_user_profile`、`netease_get_liked_songs`、`netease_get_daily_recommendations`、`netease_get_recommended_playlists`、`netease_get_listening_history`、`netease_get_recent_plays`、`netease_get_followed_artists`。
- 账号写入：`netease_like_song`、`netease_create_playlist`、`netease_update_playlist`、`netease_delete_playlist`、`netease_update_playlist_tracks`、`netease_follow_artist`、`netease_daily_signin`。
- 会话：`netease_login_status`、`netease_login_qr_start`、`netease_login_qr_check`、`netease_logout`。

需要登录才能使用的工具，如果返回 301 / “需要登录”，按上面的登录流程处理。

## 写操作规则

- 任何会修改账号的调用都必须先得到用户的明确确认。用自然语言说明要修改什么、涉及哪些歌单或歌曲。
- 不要把“用户之前同意过类似操作”当成对这次具体修改的同意。
- 删除歌单是不可逆操作：先确认歌单名称、ID、所有权和后果，得到明确同意后才能传 `confirm: true`。
- 修改歌单名称/简介、喜欢/取消喜欢、加/删歌曲、关注/取消关注歌手、签到也都是真实账号变更，同样要先确认。
- 批量增删歌曲前先核对歌单 ID 和歌曲列表；不要猜 ID。一次操作不要提交远超需要的数量。
- 工具返回 `isError: true` 时，不要声称成功。读取 `error.message`，向用户解释，并根据需要建议下一步。
- 如果服务是只读模式，写入工具不会出现；告诉用户需要在云电脑以 `--read-only` 之外的方式重启服务才能修改。

## 常见流程

### 找歌并加入歌单

1. `netease_search { keywords: "…", type: "song" }` 找到歌曲 ID。
2. `netease_get_user_playlists` 找到当前用户的歌单 ID，并确认 `owned=true`。
3. 用户确认后：`netease_update_playlist_tracks { playlist_id, song_ids, op: "add" }`。

### 新建歌单

1. 用户确认后：`netease_create_playlist { name, private }`。
2. 读取返回的 `playlist.id`。
3. 用户确认后，用 `netease_update_playlist_tracks` 添加歌曲。

### 管理“我喜欢的音乐”

- `netease_get_liked_songs` 按喜欢时间倒序返回歌曲和 `liked_at`。
- 用户确认后：`netease_like_song { id, like: true|false }`。

### 查看并整理账号

- 用 `netease_get_user_profile`、`netease_get_user_playlists`、`netease_get_listening_history`、`netease_get_recent_plays` 汇总信息。
- 只读分析可以自由进行；提出修改建议后先等用户同意。

### 每日签到

- 用户确认后调用 `netease_daily_signin`。如果返回 `already_signed: true`，告诉用户今天已经签过。

## 回复要求

- 用简洁的 JSON 结果回答问题，不要输出整段受版权保护的歌词，必要时只概括或引用一两句。
- 不要编造工具没有返回的账号信息、播放记录或修改结果。
- 不要输出 Cookie、token、完整请求头或其他凭据。
- 如果用户要求修改但还没有明确确认，先列出计划和影响，等待用户确认。
- 如果登录已失效，不要反复重试写操作；先重新登录。
