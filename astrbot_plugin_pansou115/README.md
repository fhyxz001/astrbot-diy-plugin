# 盘搜 115 转存插件 (`astrbot_plugin_pansou115`)

基于 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 的网盘资源搜索与转存插件：调用 [盘搜 (PanSou)](https://github.com/fish2018/pansou) API 搜索 115 网盘资源，返回编号列表供用户选择，确认后自动将所选分享转存到指定的 115 网盘目录。

## 功能特性

- **自然语言 & 指令双触发**：
  - 自然语言：`用盘搜找一下 流浪地球`、`帮我用盘搜搜一下三体`、`盘搜搜索 沙丘2` 等
  - 斜杠指令：`/盘搜 <关键词>` 或 `/pansou <关键词>`
  - 状态自检：`/盘搜状态` 或 `/115状态`（检查 PanSou 连通性、115 Cookie 登录状态及转存目录）
- **磁力 / ed2k 链接云上传（115 离线下载）**：
  - 直接复制发送 `magnet:?...` 或 `ed2k://|...` 链接（支持单条或多条批量发送），或使用 `/离线 <链接>`、`/云上传 <链接>`
  - 同样遵循目录配置策略：仅配置 1 个目录时直接提交云上传；配置多个目录时会询问要上传到哪个目录
- **交互式多轮选择**：
  - 返回带编号的 115 资源列表（自动解析链接与提取码）
  - 回复单个序号（如 `1`）或多个序号（如 `1 3`、`1,3`）即可转存，支持回复 `取消` 退出
  - 支持配置多个转存目录：仅配置 1 个目录时选完资源直接转存；配置多个目录时会自动询问要转存到哪个目录（也支持临时输入以 `/` 开头的自定义目录）
- **灵活的后台设置（AstrBot WebUI）**：
  - 盘搜服务地址（可选配置 PanSou 用户名/密码或 Bearer Token）
  - 115 网盘 Cookie
  - `target_dirs`：115 转存目录列表（支持路径如 `/盘搜转存`、`/影视/电影`，支持 `别名|路径` 如 `电影|/影视/电影`，不存在时自动创建；也支持直接填目录 CID 数字，根目录填 `0` 或 `/`）

## 安装方法

1. 将本目录完整放入 AstrBot 的 `data/plugins/astrbot_plugin_pansou115` 目录下（或通过 Git 仓库安装）。
2. 在 AstrBot WebUI 的 **插件** 页面点击重载/启用本插件。
3. 打开本插件的 **配置** 页面，填写：
   - `pansou_url`：你部署的 PanSou 地址（例如 `http://127.0.0.1:8888`）
   - `cookie_115`：从浏览器登录 `https://115.com` 后在开发者工具网络请求头中复制的 Cookie（需包含 `UID`、`CID`、`SEID` 等字段）
   - `target_dirs`：目标转存目录列表（默认 `["/盘搜转存"]`，可按需添加多个目录）

## 目录结构

- `metadata.yaml`：AstrBot 插件元数据
- `_conf_schema.json`：WebUI 可视化配置架构
- `requirements.txt`：Python 依赖声明
- `main.py`：AstrBot 插件入口（正则/指令触发与 `session_waiter` 交互流程）
- `pansou_client.py`：PanSou `/api/search` 与 `/api/auth/login` 异步客户端
- `cloud115_client.py`：115 网盘 Web API 异步客户端（Cookie 校验、目录解析/创建、分享快照解析与转存）
