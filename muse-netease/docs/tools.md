# 工具参考

工具名都以 `netease_` 开头。除特别注明外，工具成功时返回：

```json
{
  "content": [
    { "type": "text", "text": "{\"ok\":true,...}" }
  ]
}
```

工具失败时 MCP 结果带 `isError: true`，文本内容为：

```json
{ "ok": false, "error": { "message": "...", "code": 301 } }
```

`code` 可能是网易云业务码（例如 512）、连接器错误码（例如 `INVALID_ARGUMENT`、`CONFIRMATION_REQUIRED`）或负数网络错误码。登录类工具成功后自动把新的 Cookie 写入本机文件。

## 登录

| 工具 | 作用 | 参数 | 登录 |
| --- | --- | --- | --- |
| `netease_login_status` | 当前是否登录、账号昵称、UID、VIP 状态和 Cookie 来源 | 无 | 可选 |
| `netease_login_qr_start` | 生成扫码登录二维码，返回 PNG 图片和文本 | 无 | 不需要 |
| `netease_login_qr_check` | 检查二维码状态；成功时保存登录 | `login_key`（必填），`wait_seconds`（0–50，默认 25） | 不需要 |
| `netease_logout` | 清除连接器保存的登录状态 | 无 | 可选 |

只需要用户用网易云音乐 App 扫码一次；不要在 Muse 对话里收集 Cookie。

`netease_login_qr_start` 返回两个 content 块：一个 `image/png`（base64 数据）和一个 JSON 文本。JSON 中有：

- `login_key`：传给 `netease_login_qr_check`。
- `qr_url`：二维码原始内容，仅用于调试 / 自己生成图片。
- `qr_image_path`：服务主机上保存的 PNG 路径；远程 Muse 不能直接读取时，用图片块或 `qr_text`。
- `qr_text`：深色背景下使用的 Unicode 二维码；若客户端无法显示图片，可在云电脑上运行 `muse-netease login`。
- `expires_in_seconds`：通常约 300 秒。

常见检查状态：

- `waiting`：还没扫码。
- `scanned`：已扫码，等待手机上确认。
- `success`：已登录并保存。
- `expired`：二维码过期，重新 start。
- `blocked`：网易云返回风控码 8821；改用 Cookie 登录。

## 公开发现

不需要登录。返回结果里的 `link` 是 `music.163.com` 页面链接；连接器本身不会打开浏览器。

| 工具 | 作用 | 参数 |
| --- | --- | --- |
| `netease_search` | 搜索歌曲、专辑、歌手、歌单、用户、歌词或播客 | `keywords`；`type`（`song` 默认 / `album` / `artist` / `playlist` / `user` / `lyric` / `podcast`）；`limit`（1–50，默认 10）；`offset` |
| `netease_get_song` | 批量歌曲详情 | `ids`（1–200 个歌曲 ID） |
| `netease_get_lyrics` | 歌词、翻译、罗马音 | `id`；`with_timestamps`（默认 false） |
| `netease_get_playlist` | 歌单信息和歌曲，支持分页 | `id`；`limit`（1–500，默认 50）；`offset` |
| `netease_get_album` | 专辑信息和曲目 | `id` |
| `netease_get_artist` | 歌手简介、热门歌曲、可选专辑 | `id`；`top_songs`（1–50，默认 20）；`include_albums`；`album_limit`；`album_offset` |
| `netease_get_toplists` | 官方排行榜列表 | 无 |
| `netease_get_comments` | 歌曲 / 歌单 / 专辑 / MV 评论 | `id`；`resource_type`（默认 `song`）；`limit`；`offset` |
| `netease_get_similar_songs` | 相似歌曲 | `id`；`limit`（1–50，默认 20） |
| `netease_get_highquality_playlists` | 按风格 / 场景标签获取精品歌单 | `cat`（默认 `全部`）；`limit`；`before`；`list_tags`（查看所有标签） |

## 账号与个人数据

不传 `uid` 时使用当前登录用户；显式传 `uid` 可以查询他人的公开数据。

| 工具 | 作用 | 参数 | 登录 |
| --- | --- | --- | --- |
| `netease_get_user_playlists` | 用户创建和收藏的歌单，标出是否本人创建 | `uid`；`limit`；`offset` | 查本人或非公开数据时需要 |
| `netease_get_user_profile` | 主页、等级、听歌数、粉丝 / 关注、认证等 | `uid` | 查本人时需要 |
| `netease_get_liked_songs` | “我喜欢的音乐”，按喜欢时间倒序，带 `liked_at` | `uid`；`limit`（1–500，默认 50）；`offset` | 查本人或私有数据时需要 |
| `netease_get_daily_recommendations` | 当前账号的每日推荐歌曲 | 无 | 需要 |
| `netease_get_recommended_playlists` | 当前账号的推荐歌单 | 无 | 需要 |
| `netease_get_listening_history` | 听歌排行（`week` 最近一周 / `all` 所有时间） | `uid`；`period`；`limit` | 查本人或私有数据时需要 |
| `netease_get_recent_plays` | 最近播放，带时间和“几分钟前” | `limit`（1–100，默认 10） | 需要 |
| `netease_get_followed_artists` | 当前账号关注的歌手 | `limit`；`offset` | 需要 |

## 账号写入

这些工具会真实修改你的账号。Muse 在执行前必须向你说明并取得明确同意。只读模式下这些工具不会出现在 `tools/list` 中。

| 工具 | 作用 | 参数 | 说明 |
| --- | --- | --- | --- |
| `netease_like_song` | 喜欢 / 取消喜欢一首歌 | `id`；`like`（默认 true） | 可逆 |
| `netease_create_playlist` | 新建歌单 | `name`（1–40 字符，必填）；`private`（默认 false） | 返回新歌单 ID |
| `netease_update_playlist` | 修改歌单名称和 / 或简介 | `id`；`name`；`description`（空字符串可清空） | 至少提供一个修改字段；不改隐私设置 |
| `netease_delete_playlist` | 删除自己创建的歌单 | `id`；`confirm`（必须为 true） | 不可撤销；收藏的他人歌单会被拒绝 |
| `netease_update_playlist_tracks` | 向歌单添加或移除歌曲 | `playlist_id`；`song_ids`（1–500 个）；`op`（`add` 默认 / `remove`） | 歌单必须属于当前用户；网易云 512 时会重试一次 |
| `netease_follow_artist` | 关注 / 取消关注歌手 | `id`；`follow`（默认 true） | 可逆 |
| `netease_daily_signin` | 每日签到 | `type`（`android` 默认 / `web`） | 已签到会返回 `already_signed: true` |

## 多步流程建议

### 登录

```text
netease_login_status
→ 若未登录：netease_login_qr_start
→ 扫码确认后：netease_login_qr_check { login_key, wait_seconds: 25 }
→ 可重复 check；成功后再 status
```

### 往歌单加歌

```text
netease_search { keywords: "…", type: "song" }        # 找歌曲 ID
netease_get_user_playlists                              # 找自己的歌单 ID
netease_get_playlist { id: <歌单ID> }                   # 核对当前内容（可选）
netease_update_playlist_tracks {
  playlist_id: <歌单ID>, song_ids: [<歌曲ID>], op: "add"
}
```

### 新建歌单并加歌

```text
netease_create_playlist { name: "雨天" }
→ 返回 playlist.id
netease_update_playlist_tracks { playlist_id: id, song_ids: [...], op: "add" }
```

### 删除歌单

```text
netease_get_playlist { id }        # 确认不是“我喜欢的音乐”或收藏歌单
netease_get_user_playlists        # 确认所有权
netease_delete_playlist { id, confirm: true }

# 以上步骤只是建议；工具本身要求 confirm=true，
# 并对可达的已收藏 / 喜欢歌单做保护。
```

## 只读模式

命令：

```bash
muse-netease serve --http --read-only
# 或
MUSE_NETEASE_READ_ONLY=1 muse-netease serve --http
```

禁用：

- `netease_like_song`
- `netease_create_playlist`
- `netease_update_playlist`
- `netease_delete_playlist`
- `netease_update_playlist_tracks`
- `netease_follow_artist`
- `netease_daily_signin`

登录、退出和所有查询工具仍可用。只读是服务端过滤：即使 Muse 知道工具名，调用也会失败。
