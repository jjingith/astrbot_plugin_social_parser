# 更新日志

## v4.2.3

- 所有解析后的发送文案一律不含链接：
  - 新增 `core/common/text_utils.py` 的 `strip_links()`，移除正文中的 `http(s)/ftp` URL、
    带路径裸域名与 `www.` 域名，并清理残留空白，中文标点边界不会误吞正文。
  - 移除 B站 / 抖音 / 小红书 / 微博 / X / YouTube / 禁漫天堂摘要里的「链接：」行，
    并对摘要、卡片渲染文字（title/text）、各错误通知文案统一去链接。
  - 主 social 管道对作者、标题、正文、失败原因与最终文案统一清洗。

- 修复 X（Twitter）部分推文解析报错 `KeyError: slice(None, 30, None)` /
  `'dict' object has no attribute 'strip'`：fxtwitter 新版返回中 `tweet.text` 可能为空，
  正文放在 `tweet.raw_text` 对象里（`{"text": "..."}`）。新增 `_sp_coerce_text()` 统一把
  字符串 / 对象 / 列表正文归一化为文本，并用于 X 两个解析节点及各平台正文赋值。

- 修复小红书「未删除但提示分享链接失效或内容已删除」：
  - 小红书风控拦截时会重定向到 `/website-login/captcha?...verifyType=...`，页面不含
    `window.__INITIAL_STATE__`。旧逻辑把所有缺少该状态的情况都判为「已删除」。
  - 现检测最终 URL / HTML 中的 captcha、website-login、verifyType 等验证页特征，
    抛出可重试的「小红书触发风控验证（非内容删除）」而不是误报删除。
  - 解析流程复用同一个 ClientSession 共享访客 Cookie，升级桌面 UA（Chrome 131）并补全
    Accept-Language / Referer / Sec-Fetch 等浏览器请求头，降低触发验证码的概率。
  - 修复 `window.__INITIAL_STATE__` JSON 解析失败（`Expecting value`）：改为按括号配对
    截取完整对象，不再依赖 `(.*?)</script>` 截断；仅在字符串外部替换
    `undefined` / `void 0` / `NaN` / `Infinity` 为 `null`，并将 `new Set([...])` /
    `new Map(...)` 转为数组 / 对象，避免误改正文内容。
- 禁漫天堂 PDF 改为**直接给 PDF 设置打开密码**（AES-256），不再在 PDF 外套加密 ZIP；
  发送文件后缀回归 `.pdf`，打开时需输入密码查看内容。新增 `pypdf>=4.0.0` 依赖。

## v4.2.2

- 禁漫天堂 PDF 防封号加固：`PDF` 发送方式下，生成的 PDF 会再套一层 AES-256 加密 ZIP 压缩包后发送
  （文件后缀为 `.zip`，内部为原 PDF），避免 QQ 直接扫描 PDF 内容触发封号。
- 压缩包密码默认为车牌（如 `JM1498616`）；通过链接解析没有车牌时按本子编号自动生成 `JM<本子编号>`。
  摘要文本同步新增「密码：JM1498616」一行，方便接收者直接复制解压。
- `jm_settings` 新增 `pdf_password` 配置：留空=使用车牌；填写自定义文本=使用自定义密码；
  填 `off` / `关闭` / `不加密` = 关闭加密，直接发送 PDF。`ZIP` / `图片` / `文件` 模式不受影响。
- `requirements.txt` 新增 `pyzipper>=0.4.0` 依赖（用于生成加密 ZIP）。

## v4.2.1

- 禁漫天堂支持「车牌」触发解析：消息中出现 `JM1498616`（大小写、`JM 1498616`、`禁漫车：JM1498616`
  等写法均可）会自动按 `album` 链接解析并发送，摘要中附加「车牌：JM1498616」；5~9 位数字限制
  与前后边界校验避免误伤普通聊天内容。
- 禁漫天堂域名自动更新：当所有候选域名都不可用（解析或下载全部失败）时，自动从禁漫发布页
  `https://jmcomicvv.site/`（备用 `https://jmcomicgo.org/`）抓取最新主站域名列表，新域名优先
  重试一次；成功拉取后缓存到 `cache/jmcomic/domains.json`（24 小时有效），并带 120 秒冷却
  避免频繁请求发布页。`jm_settings.domain` 手动指定域名时仍以手动配置为准。
- 禁漫天堂请求参数收紧：单个域名最多重试 1 次、单次请求 15 秒超时，避免死域名长时间重试拖慢
  「自动拉取最新域名」的触发（实测全部内置域名失效时可 ~19 秒内完成刷新并重试成功）。

## v4.2.0

- 新增禁漫天堂（JMComic / 18comic）链接解析：自动识别 `/album/<id>` 与 `/photo/<id>` 链接
  （支持 `18comic.vip`、`jmcomic-zzz.org`、`comic18j-*.com` 等域名，含无协议头链接）。
- 解析使用 `jmcomic` 库：默认走 `api` 客户端，失败自动回退 `html` 客户端（或按 `jm_settings.client_type` 指定）；
  支持自定义域名 / Cookie；复用插件 `proxy_url` 代理。
- 支持 `jm_settings` 配置组：发送方式（`PDF` / `ZIP` / `图片` / `文件`，默认 PDF）、
  最多下载页数、多章本子最多解析章节数、客户端类型、自定义域名、Cookie、下载并发数、是否保留缓存文件。
- 支持图片乱序还原与下载失败单页跳过；发送完成后默认清理 `cache/jmcomic` 下的临时文件。
- `requirements.txt` 新增 `jmcomic>=2.7.1` 依赖；`enable_platforms` 新增「禁漫天堂」选项。

## v4.1.2

- 修复受限 Instagram 内容被误解析为一堆站点图标的问题：
  - yt-dlp 返回 `This content isn't available to everyone / can't be seen by certain audiences` 时，
    识别为「受众限制」，直接给出明确提示并停止解析，不再回退到网页抓取。
  - 网页兜底的 CDN URL 过滤排除 `static.cdninstagram.com/rsrc.php`（站点 CSS/JS/图标），
    只保留 `/v/`、`/vp/` 或图片 / 视频扩展名的真实媒体链接。
  - 实测受限 Reel：yt-dlp 正确置位、网页兜底返回空；正常公开 Reel 的 yt-dlp 解析不受影响。
- **恢复 Instagram 强制免 Cookie 约束**：按用户明确要求，Instagram 链路不再读取任何登录 Cookie
  （`cookie_path` 强制置空，跳过 Cookie 状态检查，提示文案与配置说明同步更正）；
  `cookies/instagram/cookies.txt` 恢复为 `cookies.txt.disabled`。受限内容只能通过
  第三方中转或发布者公开后解析。

## v4.1.1

- 修复 Instagram 视频偶发下载失败：fbcdn 直链会间歇性出现 SSL EOF / 连接重置，原先
  `_download_direct_file()` 单次失败即整条解析失败。现对网络类异常做 3 次退避重试；
  若重试仍失败，自动改用 yt-dlp 原生通道重新解析并下载该帖子（会拿到新的签名直链）。
  实测同一链接第 1 次 SSL EOF、第 2 次重试成功，yt-dlp 兜底通道也能正常合并音轨。

## v4.1.0

- 修复 YouTube 解析失败：不再硬编码 `player_client: ["android"]`，改为跟随配置面板的
  「请求客户端」（默认交给 yt-dlp 自动选择）；默认客户端遇到 `Requested format is not available`
  或 403 时自动回退 `tv_embedded`，并保留原来的分轨合并重试。
- 新增 Pixiv（P 站）作品解析：支持 `/artworks/<id>`、`/i/<id>`、`pixiv.me` 短链，
  可解析多图插画 / 漫画并发送原图；うごイラ（动图）会下载帧包并用 FFmpeg 合成为 MP4 发送。
  公开作品匿名可用；年龄限制 / 私密作品可在 `cookies/pixiv/cookies.txt` 放置登录 Cookie。
- 新增 ArtStation 作品解析：支持 `/artwork/<id>` 与 `/projects/<id>`，走官方 `projects/<id>.json` 接口（需完整浏览器请求头绕过 Cloudflare），发送作品图片；作品内嵌的 YouTube / Vimeo 视频会交给 yt-dlp 下载，图片与视频会一并发送。限制级 / 私密作品可在 `cookies/artstation/cookies.txt` 放置登录 Cookie。
- 图片下载为 `i.pximg.net` 补上必需的 `Referer: https://www.pixiv.net/`，否则原图返回 403。
- 修复 Pixiv 图片发送超时（NapCat `sendMsg` retcode 1200）：Pixiv 原图常为数 MB，`Image` 组件会被 aiocqhttp 转成 base64 再经 WebSocket 发给 NapCat，容易触发 QQNT 回调超时。现在 Pixiv 图片改用 `File` 组件直接发送本地原文件，不做任何压缩或降质。
- Instagram 新增 yt-dlp 免 Cookie 直连作为第一优先通道，公开内容无需登录态即可抓取；失败后再回退第三方中转与官方 Cookie。新增配置 `instagram_settings.use_ytdlp`。
- X 带 `possibly_sensitive` 标记的图文 / 视频在发送前统一上下翻转，并修复 syndication 返回残缺数据时敏感标记被丢弃的问题。
- 视频下载兜底：Instagram DASH 纯视频流会合并独立音轨；检测到下载结果无音轨时自动用 yt-dlp 分轨合并重下，避免发出无声视频。
- README 与插件元数据同步补全 Pixiv / ArtStation 等新平台描述。

## v4.0.3

- 修复 X 图集把 `t.co` 短链当成图片下载、导致客户端发送失败的问题：
  syndication 的 `mediaDetails` 里 `url` 字段是 `t.co` 短链（指向 HTML 页面），
  真正的图片地址在 `media_url_https`；现已改为优先取 `media_url_https` 并过滤 `t.co` 链接，
  同时对同一张图去重，避免同一张图被重复下载发送。
- 图片下载增加有效性校验：响应 `Content-Type` 非 `image/*` 时直接跳过；
  文件体积过小或文件头不是 JPEG / PNG / GIF / WebP 魔数的一律丢弃并清理临时文件，
  不再把网页或损坏文件当成图片发给客户端（此前会导致 QQ「rich media transfer failed」）。

## v4.0.2

- 修复国内环境下 X（Twitter）视频直链下载失败的问题：`video.twimg.com` 直连会被重置
  （`ConnectionResetError 10054`），原先下载失败后只会回退成「视频下载失败」提示。
  现在 X 视频直链只要配置了代理就**优先走代理**，仅在未配置代理时才直连
  （代理下载失败时会自动回退直连重试一次）。

## v4.0.1

本次为 4.0.0 合并后的功能修复与体验完善：

- 修复 Cookie 未接入解析链路的问题：配置面板填写的 `youtube_settings.cookies` 与
  `weibo_settings.cookies` 现会落盘到插件数据目录并被 yt-dlp 链路读取；
  未配置或文件缺失时回退到插件目录 `cookies/<平台>/cookies.txt`。
- 补回微博 / X 的分享卡片（JSON 卡片）识别：卡片中抽出的链接会直接注入 yt-dlp 链路解析，
  与 B站 / 抖音 / 小红书 的卡片识别行为保持一致。
- 修复合并后 mixin 方法重名导致的解析失败：`SocialYtdlpMixin` 的 Cookie 状态检查与
  `BilibiliMixin` 的同名异步方法冲突（MRO 中后者优先），微博 / X 等 yt-dlp 链路会拿到
  协程对象并抛出 `'coroutine' object is not subscriptable`；已重命名为 `_sp_check_cookie_status`。
- 修复 Instagram 失败时的误导性输出：未加载到登录态 Cookie 时不再返回「Cookies缺失」占位内容
  被渲染成「解析成功」，改为明确报错并给出可操作的提示（配置第三方中转或改用登录态 Cookie）。
- 新增 `instagram_settings.mirror_url` 可选配置：Instagram 官方通道对匿名请求一律返回
  `login_required`，而长期挂载登录态 Cookie 又容易导致账号被封；填写第三方解析 / 中转地址后
  （`{url}` / `{code}` 占位符），插件会在尝试 Cookie 之前优先走它，并从返回的 JSON / HTML 中
  自动提取文案与图片、视频直链。未填写时不改变原有行为。
- 修复 X 纯图片推文 / 敏感内容推文解析不出内容：
  - `cdn.syndication.twimg.com/tweet-result` 需要附带由推文 id 推导的 `token`，
    缺失时接口只返回空对象或 tweet tombstone，导致只有文字、没有媒体；
  - 第三方兜底节点从 `api.vxtwitter.com`（已被 Cloudflare 拦截返回 403）改为
    `api.fxtwitter.com`（v2 结构），并保留旧结构的兜底解析。
- X 视频的时长 / 分辨率改为优先读取第三方节点返回的 `duration` / `width` / `height`，
  不再固定为 `0`（缺失时仍由 ffmpeg 探测兜底）。
- 修复时长 / 分辨率显示不对：Instagram 等平台的 yt-dlp 元数据与直链下载通道都不带回
  `duration` / `width` / `height`，原先统一显示为「00:00 / 未知」；现在视频下载完成后会用
  ffmpeg 对实际文件探测一次，缺失时补全这两个字段。
- 修复视频下载失败时把 yt-dlp 缩略图（视频封面 / 作者头像）当成图文内容发出的问题：
  视频帖下载失败会丢弃这类缩略图，并明确提示「视频下载失败」及失败原因。

## v4.0.0

首个发布版本。整合了两条解析链路：

- **B站 / 抖音 / 小红书**：沿用 `astrbot_plugin_link_resolver` 的原生解析实现
  （原项目作者 acacia，AGPL-3.0），支持多 P、画质与编码选择、无水印原图优先、Cookie 登录。
- **微博 / X / YouTube / Instagram / TikTok**：yt-dlp 解析链路由本项目作者与 AI（Grok、DeepSeek）
  协作打磨而成。

本次合并要点：

- 平台路由明确化：B站 / 抖音 / 小红书 走原生解析，微博 / X / YouTube / Instagram / TikTok 走 yt-dlp，
  避免两条链路争抢同一链接。
- 新增 `proxy_url` 配置，供 yt-dlp 链路的海外平台使用，留空即直连。
- 支持分享卡片识别、文字摘要 / 渲染卡片、合并转发、表情回应、群黑白名单、
  媒体数量与最大视频体积限制、卡片渲染字体管理。
