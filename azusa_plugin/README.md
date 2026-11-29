# 梓喵 PT 助手 (azusa_pt_agent)

精简版 Azusa (梓喵) PT 站漫画搜索与下载助手：仅保留**账号授权、漫画搜索、详情查看、获取下载链接、推送到 qBittorrent**核心功能。

## 特性

- **严格仅私聊可用**：禁止群聊使用（群内显式指令提示拒绝，群内普通消息完全忽略不打扰），并绑定授权私聊 UMO（支持 `allowed_umos` 白名单），防止多会话越权操作。
- **设备授权**：无需密码 / Cookie，通过站点设备授权获取签名凭证，轮询复用连接，secret 只保存在本地数据目录。
- **聚焦漫画搜索与下载**：支持搜索优惠标签高亮（如 `[Free]` / `[50%]`）、直接回复 `下一页` / `上一页` 翻页，以及 `推送1` / `推送 1,3` / `推送 1-3` / `下载1` / `详情1` 快捷操作。
- **直接确认**：需要二次确认的操作（如 `azusa 解绑`，或开启 `confirm_before_push` 后的推送）可直接回复 `确认` 或 `取消`，提示时长与 `confirm_expire_sec` 一致。
- **连接复用与热更新**：复用 `QbClient` 会话连接，支持 `user_agent` 与 `qb_*` 配置热更新。
- **自然语言工具**：精简保留 4 个搜索与下载相关 LLM 工具（`azusa_search_torrents`、`azusa_torrent_detail`、`azusa_download_link`、`azusa_push_to_qb`），AI 搜出的结果同样支持直接回复 `推送1` / `下载1`。

## 配置项

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `client_name` | `AstrBot-Azusa-Agent` | 设备授权展示名称 |
| `user_agent` | Chrome 131 UA | 请求 UA，支持热更新 |
| `allowed_umos` | `[]` | 可选私聊 UMO 白名单；留空则绑定首次授权的私聊会话 |
| `per_page` | `10` | 每页数量（1–100） |
| `confirm_expire_sec` | `180` | 二次确认有效时长（秒） |
| `confirm_before_push` | `false` | 推送到 qBittorrent 前是否需要二次确认 |
| `qb_url` | 空 | qBittorrent WebUI 地址，留空禁用推送 |
| `qb_api_key` | 空 | 可选 `X-API-Key`，未通过自动回退账密登录 |
| `qb_username` / `qb_password` | `admin` / 空 | qB WebUI 登录凭据 |
| `qb_savepath` | 空 | 推送下载保存目录 |

## 命令列表

| 命令 | 说明 |
| --- | --- |
| `azusa 授权` | 发起设备授权（首次使用必做） |
| `azusa 状态` | 查看授权状态与 qBittorrent 连接 |
| `azusa 解绑` | 删除本地凭证（支持直接回复 `确认` / `取消`） |
| `azusa 搜索 <关键词> [页码]` | 搜索站内漫画/资源 |
| `azusa 详情 <种子ID\|#序号>` | 查看简介与文件列表 |
| `azusa 下载 <种子ID\|#序号>` | 获取 1 小时有效下载链接（支持多选） |
| `azusa 推送 <种子ID\|#序号>` | 推送到 qBittorrent（支持多选） |
| `azusa qb` | 测试 qB 连接与默认保存目录 |
| `azusa 帮助` | 查看帮助 |

搜索结果返回后可直接回复：`推送1`、`推送 1,3`、`推送 1-3`、`下载1`、`详情1`、`下一页`、`上一页`。

## 测试

```bash
python -m unittest discover -s tests -t . -v
```
