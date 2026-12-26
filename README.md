<div align="center">

# astrbot_plugin_social_parser

_✨ B站 · 抖音 · 小红书 · 微博 · X · YouTube · Instagram · TikTok · Pixiv · ArtStation · 禁漫天堂 链接解析 ✨_

[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![AstrBot](https://img.shields.io/badge/AstrBot-4.16%2B-orange.svg)](https://github.com/AstrBotDevs/AstrBot)
[![Author](https://img.shields.io/badge/作者-jjingith-blue)](https://github.com/jjingith)

</div>

AstrBot 链接解析插件：自动识别聊天中的视频 / 图文链接，下载后直接发送到群聊或私聊。

---

## 📖 支持能力

| 平台 | 视频 | 图集 | 音频 | 触发形态 |
| --- | --- | --- | --- | --- |
| B站（哔哩哔哩） | ✅ | ❌ | ❌ | 链接、短链 `b23.tv`、纯文本 BV/av 号、分享卡片 |
| 抖音 | ✅ | ✅ | ❌ | 链接、短链 `v.douyin.com`、分享卡片 |
| 小红书 | ✅ | ✅ | ❌ | 链接、短链 `xhslink.com`、分享卡片 |
| 微博 | ✅ | ✅ | ❌ | 链接、短链 `t.cn`、分享卡片 |
| X（推特） | ✅ | ✅ | ❌ | 链接、分享卡片 |
| YouTube（油管） | ✅ | ❌ | ❌ | 链接、短链 `youtu.be` |
| Instagram | ✅ | ✅ | ❌ | 链接 |
| TikTok | ✅ | ❌ | ❌ | 链接 |
| Pixiv（P 站） | ✅（うごイラ转 MP4） | ✅（原图） | ❌ | 链接、短链 `pixiv.me` |
| ArtStation | ✅（内嵌 YouTube / Vimeo） | ✅ | ❌ | 链接 |
| 禁漫天堂（JMComic） | ❌ | ✅（PDF / ZIP / 图片 / 文件） | ❌ | 链接（`/album/<id>`、`/photo/<id>`）、禁漫车牌（`JM1498616`） |

- 「图集」：一次发送多张图片，数量上限由各平台 `max_media` 配置控制。
- 「音频」：**全平台不支持独立音频输出**——音频只作为视频的音轨，合流为 MP4 后随视频一起发送。

### 解析链路

| 平台 | 解析方式 | 备注 |
| --- | --- | --- |
| B站 / 抖音 / 小红书 | 原生 API / 原生解析 | 多 P 支持、画质与编码选择、无水印原图优先、Cookie 登录 |
| 微博 | yt-dlp + 访客 Cookie 回退 | 未配置 Cookie 时用访客 Cookie 解析公开博文 |
| X / YouTube / Instagram / TikTok | yt-dlp | 需可访问对应站点；YouTube 请求客户端跟随配置，失效时自动回退 `tv_embedded` |
| Pixiv | 官方 Ajax 接口 | `/ajax/illust/<id>` 系列；动图走帧包 + FFmpeg 合成 MP4 |
| ArtStation | 官方 JSON 接口 | `projects/<id>.json`；需完整浏览器请求头绕过 Cloudflare |
| 禁漫天堂 | `jmcomic` 库 | 默认 `api` 客户端、失败自动回退 `html` 客户端；支持 `18comic.vip` / `jmcomic-zzz.org` / `comic18j-*.com` 等域名；域名全部失效时自动从发布页 `jmcomicvv.site` 拉取最新域名重试 |

> 海外平台统一走 `proxy_url` 配置的代理（留空则直连）；TikTok 图文帖未做专门适配，当前按视频处理。

## 功能特性

- **链接监听**：识别文本消息中的链接，也识别 B站 / 抖音 / 小红书 / 微博 / X 分享卡片（JSON 卡片）里的链接。
- **摘要与合并转发**：摘要可选「文字摘要」或「渲染卡片」；可设置合并转发是否显示为发送者。
  所有发送文案（含正文与卡片文字）一律清洗掉链接，不附带原帖地址。
- **表情回应**：识别到链接后先点一个表情提示「开始处理」，表情 ID 与策略可配置。
- **群过滤**：黑白名单模式，私聊不受影响。
- **错误通知**：静默 / 脱敏 / 报错 三档。
- **限额保护**：统一的最大视频体积限制，以及各平台的时长 / 媒体数量上限。
- **时长与分辨率**：视频下载完成后会用 ffmpeg 探测实际文件，元数据缺失时（如 Instagram）
  自动补全时长 / 分辨率；视频帖下载失败时不会把封面图 / 作者头像当成图文内容发出。
- **X 解析节点**：syndication 接口自动附带必需的 `token`，第三方节点以 `api.fxtwitter.com`
  为主、`api.vxtwitter.com` 兜底，纯图片帖与敏感内容帖也能正常解析。
- **Pixiv 解析**：公开插画 / 漫画匿名可解析并发原图；うごイラ（动图）会下载帧包并用
  FFmpeg 合成为 MP4。为避免数 MB 原图经 base64 发送触发 QQ 超时，Pixiv 图片会以
  **本地文件**形式发送（不压缩、不降质）。
- **ArtStation 解析**：解析作品图片，并从内嵌播放器中提取 YouTube / Vimeo 链接交给
  yt-dlp 下载；图片与视频会一并发送。
- **禁漫天堂解析**：识别 `18comic.vip` / `jmcomic-zzz.org` / `comic18j-*.com` 等域名的
  `/album/<id>`（本子）与 `/photo/<id>`（章节）链接，也支持直接发禁漫车牌（如 `JM1498616`，
  大小写 / `JM 1498616` / `禁漫车：JM1498616` 均可）；域名全部不可用时会自动从禁漫发布页
  `https://jmcomicvv.site/` 拉取最新主站域名（缓存到 `cache/jmcomic/domains.json`，24 小时有效）
  并重试一次。默认解析第 1 章并把漫画页合并为 PDF，直接给 PDF 设置打开密码（AES-256，不再外套 ZIP）
  （降低 QQ 直接扫描 PDF 导致封号的风险），密码默认为车牌（如 `JM1498616`），打开文件时需输入该密码，
  摘要文本会附带「密码：JM1498616」；也可配置为 ZIP / 逐张图片 / 逐张文件，或用 `pdf_password` 自定义/关闭密码；
  支持页数上限截断、多章本子章节数限制、失败单页跳过与
  下载完成后自动清理缓存。`jmcomic` / `pyzipper` / `pypdf` 依赖会由 `requirements.txt` 自动安装；接口访问会走 `proxy_url` 代理。
- **YouTube 客户端自动回退**：不再硬编码 `android`，默认由 yt-dlp 自动选择客户端；
  遇到 `Requested format is not available` / 403 时自动改用 `tv_embedded` 重试。
- **Instagram 强制免 Cookie**：按用户要求，Instagram 解析**不会读取任何登录 Cookie**。
  公开内容由 yt-dlp 无登录态抓取，失败后回退第三方解析中转；受限内容需发布者公开后
  才能解析。
- **字体管理**：中文主字体与 Emoji 字体（可自动安装，也可指定本机字体路径），用于卡片渲染。
- **任务清理**：插件重载时中断上一轮未完成的解析任务，并管理下载缓存与临时文件生命周期。

## 安装

1. 将本仓库放入 AstrBot 的插件目录，**目录名建议与仓库名一致**：

   ```
   AstrBot/data/plugins/astrbot_plugin_social_parser/
   ```

   > 目录名只决定插件配置文件的路径 `data/config/{目录名}_config.json`；
   > 改成其它名字（例如 `social_parser`）也能正常运行，只是配置文件会随之改名。

2. 依赖会由 AstrBot 依据 `requirements.txt` 自动安装。
3. 安装 **FFmpeg**（音视频分离流合流 / 转码需要）：

   - Windows：`winget install Gyan.FFmpeg`，或手动解压后加入 PATH；
   - Linux：`apt install ffmpeg` / `dnf install ffmpeg`；
   - 未加入 PATH 时，插件会尝试以下路径：`C:\ffmpeg\bin\ffmpeg.exe`、`C:\ffmpeg\ffmpeg.exe`、`/usr/bin/ffmpeg`、`/usr/local/bin/ffmpeg`。

4. 重启 AstrBot，或在 WebUI 插件管理页重载插件。

## 配置

所有配置在 **WebUI → 插件管理 → social_parser** 中修改（由 `_conf_schema.json` 自动生成表单）。

| 配置组 | 作用 |
| --- | --- |
| `enable_platforms` | 勾选要启用解析的平台 |
| `proxy_url` | yt-dlp 链路（微博 / X / YouTube / Instagram / TikTok）使用的代理，留空直连 |
| `bili_settings` | B站：画质、编码、多 P 数量、时长上限、Cookie、摘要模式、合并发送 |
| `douyin_settings` | 抖音：媒体数量上限、摘要模式、合并发送 |
| `xhs_settings` | 小红书：原图、大图转文件阈值、摘要模式 |
| `weibo_settings` | 微博：媒体数量上限、原图、合并发送、Cookie |
| `twitter_settings` | X：媒体数量上限、合并发送 |
| `instagram_settings` | Instagram：免 Cookie 直连开关、第三方解析中转地址（可选项，见「Cookie 与代理」） |
| `youtube_settings` | YouTube：最高分辨率、时长上限、Cookie、请求客户端、合并发送 |
| `jm_settings` | 禁漫天堂：发送方式（PDF / ZIP / 图片 / 文件）、PDF 打开密码（留空默认为车牌）、最多页数、最多章节数、客户端类型、域名、Cookie、下载并发、是否保留缓存 |
| `general_settings` | 通用：重试次数、表情回应、字体、最大视频体积、错误通知 |
| `group_filter` | 群黑白名单 |

常用项：

- `general_settings.max_video_size_mb`（默认 `200`）：超过该体积的视频不下载，`0` 表示不限。
- `general_settings.retry_count`（默认 `3`）：解析失败重试次数。
- `general_settings.error_notify_mode`（默认「静默」）。
- `general_settings.auto_install_fonts`（默认关闭）：开启后自动下载中文字体与 Emoji 字体到数据目录。

## Cookie 与代理

| 用途 | 存储位置 |
| --- | --- |
| B站 Cookie | WebUI `bili_settings.cookies` 填写，自动写入 `data/plugin_data/social_parser/cookies/bili_cookies.txt` |
| YouTube Cookie | WebUI `youtube_settings.cookies` 填写，自动写入 `data/plugin_data/social_parser/cookies/youtube_cookies.txt` |
| 微博 Cookie | WebUI `weibo_settings.cookies` 填写，自动写入 `data/plugin_data/social_parser/cookies/weibo_cookies.txt` |
| 其它 yt-dlp 平台 Cookie | 手动放置到插件目录 `cookies/<平台>/cookies.txt`（`x` / `tiktok`）；**Instagram 不使用 Cookie** |
| Pixiv Cookie | 手动放置到插件目录 `cookies/pixiv/cookies.txt`（解析年龄限制 / 私密作品时需要） |
| ArtStation Cookie | 手动放置到插件目录 `cookies/artstation/cookies.txt`（解析年龄限制 / 私密作品时需要） |

Cookie 解析优先级（微博 / X / YouTube / TikTok；Instagram 除外）：

1. 优先使用 WebUI 配置写入数据目录的 Cookie 文件（如上表 YouTube、微博两项）；
2. 若未配置或文件缺失，回退到插件目录 `cookies/<平台>/cookies.txt`。

- 微博在没有配置 Cookie 时会先尝试生成访客 Cookie 解析公开内容。
- **Instagram 强制免 Cookie**：按用户要求，Instagram 链路不会读取
  `cookies/instagram/cookies.txt`（该文件已改名为 `cookies.txt.disabled`）。
  解析顺序为：① `instagram_settings.use_ytdlp`（开启时）以 yt-dlp 无登录态抓取公开内容；
  ② `instagram_settings.mirror_url` 第三方中转（`{url}` 为帖子链接占位符、`{code}` 为帖子短码，
  未含占位符时会自动以 `?url=` 追加）。受限内容（年龄 / 地区 / 粉丝门槛）匿名通道无权访问，
  只能通过第三方中转或让发布者公开后解析。
- 插件目录下的 `cookies/` 已在 `.gitignore` 中排除，**请勿把个人 Cookie 提交到仓库**。
- 代理示例：`http://127.0.0.1:7896`。

## 目录结构

```
social_parser/
├── main.py                 # 插件入口：事件分发、平台路由、配置加载
├── metadata.yaml           # 插件元信息
├── requirements.txt        # 运行依赖
├── _conf_schema.json       # WebUI 配置表单定义
├── LICENSE                 # AGPL-3.0
├── logo.png
├── core/
│   ├── bilibili/           # B站解析与卡片渲染
│   ├── douyin/             # 抖音解析（含图集、签名、访客 API）
│   ├── xiaohongshu/        # 小红书解析与卡片渲染
│   ├── social/             # yt-dlp 链路 + Pixiv / ArtStation 官方接口解析
│   ├── weibo/  twitter/  youtube/   # 提取器与 handler（快照、正则等复用）
│   └── common/             # 路径、字体、卡片渲染器、文件生命周期等公共模块
└── tests/                  # 单元测试
```

运行时数据目录（由 AstrBot 提供）：

```
data/plugin_data/social_parser/
├── cache/                  # 各平台的视频 / 图片 / 卡片缓存
├── cookies/                # 由 WebUI 配置写入的 Cookie
└── fonts/                  # 自动安装的字体
```

## 依赖

见 `requirements.txt`：

```
httpx
bilibili-api-python>=17.4.0,<18.0.0
msgspec
Pillow
aiohttp
gmssl>=3.2.2,<4.0.0
yt-dlp>=2026.8.19
requests
urllib3
```

## 许可证

本项目以 **AGPL-3.0** 许可证发布，详见 [LICENSE](LICENSE)。

## 致谢

架构基座与 B站 / 抖音 / 小红书解析来自开源项目
[astrbot_plugin_link_resolver](https://github.com/vacacia/astrbot_plugin_link_resolver)（作者 acacia）；
微博 / X / YouTube / Instagram / TikTok 的 yt-dlp 解析链路，由本项目作者与 AI（Grok、DeepSeek）
协作打磨而成。

## 免责声明

本项目仅供学习与个人使用。请遵守各平台服务条款与著作权法规，不要用于商业用途或传播侵权内容。
