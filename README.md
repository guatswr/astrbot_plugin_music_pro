# 点歌插件Pro

基于 AstrBot 的音乐点歌插件，支持网易云音乐搜索、播放和卡片分享。

## 功能

- `/点歌 歌名` - 搜索歌曲，回复数字选择
- `/下载歌曲 歌名`（或 `/下歌 歌名`）- 选择歌曲并发送命名后的音频文件
- `/曲库上传` - 按提示录入“歌名-作者”并上传本地曲库音频
- 选定网易云歌曲后先发一张「听歌手册」，展示曲风、节拍、制作名单与听歌提示
- 自动生成网易云音乐 Ark 卡片（点击跳转、在线播放）
- 群友分享网易云单曲卡片时，自动上传歌曲群文件，优先无损
- 发送卡片后继续发送语音，失败时降级为文本链接
- 优先请求非试听的高音质音源，发送时不主动裁剪
- aiocqhttp 优先使用 OneBot 直链发送语音，卡片后显示预计加载时间
- aiocqhttp 在卡片发出后清理选歌列表和序号，语音完成后清理加载提示
- 支持 LLM 调用（对 AI 说"放首歌"即可）

## 安装

### 方式一
在 AstrBot 中使用仓库地址 `https://github.com/guatswr/astrbot_plugin_music_pro` 安装。

### 方式二：压缩包上传安装

1. 从 [发布页](https://github.com/guatswr/astrbot_plugin_music_pro/releases) 下载插件压缩包
2. 在 AstrBot 管理面板上传安装
3. 重启 AstrBot

## 配置

在插件界面 → 插件设置中配置 `nodejs_base_url`，指向兼容
[NeteaseCloudMusicApi](https://www.npmjs.com/package/NeteaseCloudMusicApi) 的服务根地址。
服务地址支持 HTTP 或 HTTPS，例如 `http://localhost:3000`。

出于可用性考虑，插件不再内置第三方公网 API 地址。

会员歌曲需要在 `nodejs_cookie` 中填写已登录会员账号的完整 Cookie，例如
`MUSIC_U=...; __csrf=...`。可从浏览器开发者工具中复制一次能够返回完整音源的
`song/url/v1` 请求的 `Cookie` 请求头。Cookie 属于账号凭据，请勿分享、记录到日志
或提交到仓库；失效后需要重新获取。

`audio_quality` 用于选择播放音质，支持 `standard`、`higher`、`exhigh`、
`lossless` 和 `hires`。默认 `exhigh`，兼顾音质、文件大小和 QQ 语音兼容性；
无损或 Hi-Res 是否可用取决于账号权限与音乐 API 返回结果。
若语音加载仍然较慢，可将该配置调低为 `higher` 或 `standard`。

`auto_download_music_card` 默认开启，仅适用于 aiocqhttp 群聊。群友直接分享
网易云单曲 Ark 卡片（含歌曲 ID 的跳转链接）或 OneBot 网易云音乐消息时，
插件优先获取无损 FLAC，若不可用则依次尝试极高、较高和标准音质，
按接口返回的码率或音质等级选择最佳完整音源，由 NapCat 下载并上传到原群，无需 @ 机器人。
请确保机器人有群文件上传权限。私聊、机器人自己发出的卡片、纯文本链接和
歌单不会触发。没有可用的完整音源时，会提示并跳过。

`auto_download_music_link` 默认开启，与卡片下载规则相同：aiocqhttp 群聊里有人发送包含网易云单曲链接的文字消息
（例如 `https://music.163.com/#/song?id=33367332&uct2=...`，也支持 `/song/ID`、`/m/song?id=` 和 `y.music.163.com`），
插件只读取链接中的歌曲 ID，不会访问链接，并按无损优先自动上传到原群。歌单、专辑等其他链接和短链接不会触发，
同一条消息只处理一次。可单独关闭，不影响卡片下载。

`download_quality` 控制手动下载时优先请求的音质，支持与 `audio_quality` 相同的选项，
默认 `lossless`。无损和 Hi-Res 文件较大，下载与群文件上传会花费更长时间。
手动下歌和卡片下载均会在格式字段冲突时读取文件头确认格式。目标音质不可用时，
插件会尝试较低档位，并在下载提示中说明选中的音质。下载仅支持群聊。
列表、序号和等待提示会在对应步骤结束后自动撤回。

## 听歌手册

`song_info_poster` 默认开启。确认音源可用后，点歌、AI 点歌、手动下歌和
网易云卡片自动下载会先发一张图片。图片保留在聊天中，原来的选歌列表和
数字回复方式不变。本地曲库没有可靠的网易云歌曲 ID，跳过此步骤。

图片底部展示该歌曲的网易云热门评论（昵称、点赞数和评论正文），评论超过两行的部分以省略号隐藏；
没有热门评论时改为展示一条听歌提示。

图片按数据可用性展示封面、专辑、时长、发行日期、曲风、语种、制作名单、
副歌片段、歌词版本、网易云热度与评论数。节拍示意根据网易云百科标注的
BPM 等间隔绘制，不代表逐拍检测结果。下载时还显示选中的音质、格式及
接口返回的文件大小。听歌手册本身只检查歌词版本，歌词消息见下节。

插件通过已配置的网易云 API 并行获取资料，用 Pillow 在本机绘图。专辑封面以圆形嵌在黑胶唱片中央，缺封面时
使用内置图片 `assets/fallback_cover.png`，缺字段时省略对应内容。资料查询、绘图和图片发送合计最多
等待 5 秒，失败后继续原来的发歌流程。内存缓存最多 24 首，完整资料缓存
30 分钟，缺曲风或 BPM 时缓存 90 秒。缓存会保存一条热门评论文本，不保存完整歌词和音频直链。

手动打包时请保留整个 `assets/` 目录。随附的 [Droid Sans Fallback](https://android.googlesource.com/platform/frameworks/base/+/android-4.4_r1/data/fonts/DroidSansFallback.ttf)
来自 Android Open Source Project，授权说明见 [NOTICE](assets/fonts/NOTICE)。

## 群歌词消息

所有群聊默认开启，无需配置。网易云点歌语音送达，或手动下歌、文字链接自动下歌成功上传群文件后，
插件会在同一个群追加一条歌词消息；搜索列表、卡片自动下载、私聊、失败分支和 AI 点歌不会触发。

```json
{
  "lyrics_max_lines": 4,
  "lyrics_full_text": false,
  "lyrics_romaji": false
}
```

消息格式为「《歌名》· 歌词」，随后是前 `lyrics_max_lines` 行原文、同时间轴的译文，
最后附网易云歌曲页链接。在 aiocqhttp 群聊中默认以合并转发消息发送，整首只发一次。
双语歌词或附罗马音时，展示 10 句以内每句一个气泡，原文、罗马音和译文各占一行。
超过 10 句时按篇幅分组，句组之间空一行，通常控制在 20 个气泡以内。
纯原文每个气泡最多 6 句。每个气泡最多 450 字，必要时提前分段。
合并转发失败或其他平台下自动回退为单条文本消息。
译文时间轴对不上时不显示；罗马音需 `lyrics_romaji` 开启。
`lyrics_full_text` 仅应在已取得转载许可或歌词可合法完整分享时开启；
使用单条文本回退时，超过长度上限的部分会被截断，不会改用文件。

歌词通过 `/lyric/new` 获取，仅在其失败或没有原文时回退到 `/lyric`，请求不携带 `nodejs_cookie`。
逐字歌词 `yrc` 不会被当作普通 LRC 解析。纯音乐、无歌词、查询超时或发送失败都会静默跳过。
结果在内存中缓存 10 分钟（失败缓存 30 秒），同一首歌的并发请求只查询一次，日志不记录歌词内容。

## 本地曲库

发送 `/曲库上传` 后，先按 `歌名-作者` 格式回复歌曲信息，再上传一个音频
文件。支持 mp3、flac、m4a、aac、ogg、opus、wav、wma 和 ape，单个文件不能
超过 50 MB；发送 `/取消` 可以退出上传。曲库保存在
`data/plugin_data/astrbot_plugin_music_pro/music_library/`，点歌搜索结果以
`[曲库]` 标记并优先于同名网易云结果。上传进入下一阶段或完成后，会自动撤回
上一条引导和用户回复；取消或超时也会清理残留的过程消息。

曲库语音会在后台生成并复用紧凑的 MP3 缓存，点歌发送不会阻塞其他群聊的
搜索和选歌。缓存位于 `music_library/voice_cache/`，删除后会按需自动重建。

## 开发验证

```bash
python -m pip install -r requirements-dev.txt
python -m pytest
python -m compileall main.py core
```

## 贡献指南

- Star 这个项目！（点右上角的星星，感谢支持！）
- 提交 Issue 报告问题
- 提出新功能建议
- 提交 Pull Request 改进代码

## 特别鸣谢

- [CZ-API](https://api.czcn.xyz/) - 提供 Ark 卡片签名服务，让网易云音乐卡片能正常发送
- [qijieya.cn](https://api.qijieya.cn/) - 提供音乐封面代理 API，网易云音乐封面获取
- [网易云音乐 Node.js API](https://www.npmjs.com/package/NeteaseCloudMusicApi) - 底层音乐搜索和播放链接获取
- AstrBot 插件框架 - 提供 LLM 工具调用和事件系统支持
- [AstrBot](https://github.com/AstrBotDevs/AstrBot) - 提供优秀的机器人框架

