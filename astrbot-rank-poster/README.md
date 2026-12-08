# astrbot-rank-poster

AstrBot 插件：查询日榜 / 周榜 / 月榜 / 总榜海报，按图片上的序号把对应视频提交给
开放下载接口，由服务端后台下载。

> v2.1.0 起改为调用开放下载接口（`POST /api/open/download`），不再依赖
> qBittorrent 或 Motrix。

- 插件源码：[astrbot_plugin_rank_poster/](astrbot_plugin_rank_poster/)
- 插件说明：[astrbot_plugin_rank_poster/README.md](astrbot_plugin_rank_poster/README.md)
- 安装包：[astrbot_plugin_rank_poster.zip](astrbot_plugin_rank_poster.zip)
- 接口文档：[RANK_POSTER_API.md](RANK_POSTER_API.md)、[OPEN_DOWNLOAD_API.md](OPEN_DOWNLOAD_API.md)
- 本地端到端测试：`python tests/test_flow.py`

## 安装

1. 把 `astrbot_plugin_rank_poster/` 整个目录放到 AstrBot 的 `data/plugins/` 下；
   或在 AstrBot WebUI「插件」页上传 `astrbot_plugin_rank_poster.zip`。
2. 在 WebUI 插件配置中填写排行榜服务地址（默认 `192.168.1.13:2617`）、
   开放下载 Key（默认值与接口文档一致）和可选的下载子目录。
3. 重载插件，发送「排行榜」即可。

## 主要特性

- 支持 QQ、微信（个人微信 / 微信公众号 / 企业微信）、Telegram、Discord、飞书；
- 每次查询都成对请求海报图片接口与下载链接接口，保证图号与链接序号一致；
- 每页 30 张封面（服务端 3 组 × 10 张）拼成一张长图，裁剪后自动上传到自建 RangPic（咸鱼图床）并返回直链（1 小时过期），避免直接发图受限；
- 对话切换日/周/月/总榜，支持 `下一页`、`上一页`、`第2页` 翻页（最多 3 页 / 90 个视频）；
- 发海报后回复 `1-30` 提交下载，提交后保留会话支持连续选号（自动跳过重复序号）、翻页或回复 `0` 结束；
- 支持回复 `进度` 或使用 `/rankstatus` 查询近期下载任务状态与失败原因。

详细配置与说明见 [插件 README](astrbot_plugin_rank_poster/README.md)。
