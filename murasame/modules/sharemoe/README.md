# 虾萌 ShareMoe 搜图插件

聊天里发「搜图 <关键词> [N张]」，插件直接调用虾萌 ShareMoe
（pixivic.com）接口搜 Pixiv 图并把图发回原会话。
**不经过 Muse、不需要 VPS 队列**，替代旧的
`astrbot_plugin_muse_pixiv` 轮询链路（旧插件可停用/卸载，
VPS 上的 queue_server 也不再需要）。

## 用法

- `搜图 丛雨` — 找 5 张（默认张数可配）
- `搜图 丛雨巫女服 3张` — 指定张数（1–20）
- `搜图状态` — 检查 token 是否有效、当前配置

回复先发清单（编号. 标题（作者） 收藏数 + Pixiv 原帖链接），
再逐张发图。

## 筛选标准（近期热门、排除 AI）

- 搜索参数：`source=pixiv`、`mode=hot`（热门优先，前端筛选实测取值）、
  `beginDate=近90天`；凑不够自动放宽到近一年、再不限日期逐档补齐。
- 本地再按「收藏数为主 + 近期加权」排序，同一作者最多 2 张。
- 排除 AI 生成图：tags/tools 含 AI生成、AIイラスト、AI-generated、
  NovelAI、Stable Diffusion 等标记的跳过。
- 成人向（xrestrict>0）默认跳过；配置 `allow_r18` 打开后，R18 图
  **不在聊天里直接发**：先上传自建 RangPic 图床，清单里该条标注
  `[R18]` 并附图床直链。图床未配置或上传失败时只标注原因并附
  Pixiv 原帖链接，绝不回退直发。关键词里写 R18 不会自动放行，
  仍以 `allow_r18` 配置为准（过滤了 R18 结果时回复会提示开启）。
- 凑不够不凑数，少给也不塞不相关的。

## 配置

| 配置项 | 必填 | 说明 |
|---|---|---|
| `sharemoe_token` | ✅ | 虾萌登录 token，获取方法见下 |
| `default_count` | | 默认张数，默认 5（1–20） |
| `min_bookmarks` | | 最低收藏数门槛，默认 0=不限 |
| `allow_r18` | | 是否允许成人向，默认关；开启后 R18 传图床回直链 |
| `rangpic_base_url` | R18 时 ✅ | 自建 RangPic 地址，如 `http://1.2.3.4:17777` |
| `rangpic_token` | 二选一 | RangPic API Token，填了不用填账号密码 |
| `rangpic_username` | 二选一 | RangPic 账号（没填 Token 时用） |
| `rangpic_password` | 二选一 | RangPic 密码（与账号配套） |
| `image_size` | | 图片规格，默认 `large`（快）；`original`=原图（慢） |
| `proxy_url` | | 出站代理，默认空=直连；格式见下「代理设置」 |
| `rangpic_use_proxy` | | 图床上传是否走代理，默认关（图床多半内网直连） |
| `allowed_user_ids` | | 白名单（逗号分隔），留空=所有人可用，建议只填主人 |

### 代理设置（proxy_url）

NAS 直连虾萌接口/图片代理不通或很慢时，填 `proxy_url` 让插件
出站请求走代理。作用范围：虾萌 API 搜索 + 图片下载（三个图片
代理域名候选都走）；RangPic 图床上传默认**不走**代理（自建图床
多半在内网），需要时打开 `rangpic_use_proxy`。

支持格式（纯标准库实现，无第三方依赖）：

- `http://192.168.1.10:7890` — HTTP 代理（https 目标经 CONNECT
  隧道，照样加密；不要写 `https://`）
- `http://user:pass@192.168.1.10:7890` — 带账号密码
- `socks5://192.168.1.10:7891` — SOCKS5（手写 CONNECT，支持
  账号密码 `socks5://user:pass@host:port`；域名在代理端解析）

常见场景：NAS/软路由上跑 Clash/Mihomo，混合端口 7890 同时支持
HTTP 与 SOCKS5，填 `http://<Clash 所在机器IP>:7890` 即可；AstrBot
和 Clash 在同一台 NAS 且网络互通时可用 `http://127.0.0.1:7890`
（Docker 容器内 127.0.0.1 指容器自身，不通就填宿主机局域网 IP）。

留空=全部直连，且不读环境变量里的 `http_proxy` 等代理设置。
代理账号密码不会出现在日志和「搜图状态」里（只显示 host:port）。
配置后发「搜图状态」验证：会显示代理地址并实际经代理探活虾萌
接口；连接失败的报错也会提示检查代理设置。

### sharemoe_token 获取方法

虾萌登录需要图形验证码，插件无法自动登录，需要手动取一次 token：

1. 浏览器打开 https://pixivic.com 并登录你的虾萌账号
   （没有账号先注册，邮箱注册即可；这是虾萌自己的账号，
   **不是** Pixiv 账号，不要在任何镜像站填 Pixiv 密码）。
2. 按 F12 打开开发者工具 → Console（控制台），执行：

   ```js
   localStorage.getItem('sharemoe.auth.token')
   ```

3. 复制返回值（去掉两端引号）填入插件配置 `sharemoe_token`，保存并重载插件。
4. 发「搜图状态」验证：显示「虾萌接口：正常」即配置成功。

token 失效时（搜图回复 token 失效提示）重复以上步骤换新 token 即可。
token 等同账号登录凭证，不要外泄、不要发到聊天里。

## 实现说明

- 接口基址 `https://pix.ipv4.host`（pixivic.com 前端 apiBaseUrl），
  搜索 `GET /illustrations/all-sources`，登录态靠请求头
  `Authorization: <token>`；未登录/失效返回「账户未登录」。
- 图片原链在 i.pximg.net，国内直连大概率不通，插件自动替换为
  图片代理 `o.edcms.pw` 下载，失败回退 `i.pixiv.re`，再回退原链；
  下载图片字节后用 AstrBot 图片组件发送，不只发 URL。
  默认下 large（master1200），配置 image_size=original 才优先原图。
- R18 上传走 RangPic `POST /api/upload`（Token 用 Bearer 头，账号
  密码先 `POST /api/auth/login` 拿 Cookie），`expires_hours=0`
  不过期；直链从响应递归挖掘（兼容 links.bbcode 等形状）。
- 纯 Python 标准库（urllib + asyncio.to_thread），无第三方依赖，
  不阻塞 AstrBot 事件循环。
- 虾萌是免费公益服务，无 SLA，可能限流或停服；挂了换数据源即可，
  指令和回复格式不用变。

## v1.3.0 新增：代理设置

新增 `proxy_url`（http/socks5，含账号密码）与 `rangpic_use_proxy`，
见上「代理设置」。虾萌搜索与图片下载走代理，图床默认直连；
「搜图状态」显示脱敏代理地址并经代理探活；连接失败报错提示
检查代理。SOCKS5 为标准库手写 CONNECT 实现，无第三方依赖。

## v1.2.0 修复：搜图很久没反应

主人实测「搜图 丛雨」回确认后数分钟无清单无图。定位：旧版清单要等
全部图片**串行**下载完才发，且优先下原图、每张 3 个代理候选各
60s 超时串行重试，NAS 到图片代理慢时可叠加到数分钟且无任何反馈。

修复：

- 先发清单、后下载发图；R18 直链上传完成后补发一条。
- 图片并发下载（最多 5 张并行）；默认下 `large` 大图
  （配置 `image_size`，可改 `original` 下原图）。
- 超时收紧：搜索单请求 15s、图片单代理 15s、单图总预算 45s；
  搜索只在结果不足时才翻页/放宽日期档位。
- 整体 120 秒未完成会主动回复当前卡在哪一步，不再无限沉默。
- 确认消息之后的结果改用主动发送，不再 yield，避免被其他插件
  在 result_decorate 阶段截断（meme_manager stopped propagation）。
- 全流程日志：AstrBot 日志搜 `[sharemoe_search]` 可看搜索档位/
  结果数、每张下载 host 与耗时、上传与发送进度，定位卡点。
