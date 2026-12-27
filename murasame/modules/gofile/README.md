# GoFile 自动转存 · AstrBot ≥ 4.10.4

在 AstrBot 插件管理中上传 ZIP，安装依赖并启用。在插件配置中设置以下选项，保存后重载插件：

- `download_dir`：机器人所在机器的下载目录，默认 `data/gofile`，相对于进程工作目录。建议使用独立的绝对路径，如 `D:\Downloads\GoFile` 或 `/downloads/gofile`。不要选插件、脚本或自动执行目录。Docker 可将宿主机目录挂载到 `/downloads`，确保容器有写权限。
- `proxy`：留空直连，支持 `http://127.0.0.1:7890`、`socks5://127.0.0.1:1080` 等。Docker 内的 127.0.0.1 指容器本身。代理用于 API 和文件请求。
- `api_token`：`https://gofile.io/d/AbCd12` 一类分享链接需填写有 Premium 权限的 GoFile API Token，见 [GoFile 官方接口](https://gofile.io/api)。公开 `https://store.gofile.io/download/direct/…/文件名` 不需要 Token。不支持加密分享。请保护配置文件，不要将 Token 发到聊天里。
- `allowed_users`：管理员默认可用，其他用户须添加平台用户 ID。仅添加可信用户，跨平台同 ID 也会匹配；授权用户共用一个下载目录、账号及配额。
- `max_mb`、`max_files`：每条链接默认最多新下载 2048 MiB、处理 100 个文件。不是全局磁盘配额。`notify` 控制是否向原会话反馈结果。

私聊或群里按原有方式唤醒 AI，发送含链接的消息即可，不需要命令。仅处理进入 AI 请求的当前消息文本，不扫描历史、机器人回答或未唤醒的群消息。正常聊天仍会将消息发给模型。

文件按分享码或直链 ID 建子目录，保留分享中的子目录结构。下载串行执行，最多 20 条待处理及运行中链接；重复任务合并。已存在的同名文件跳过，已知大小不符时报错，不校验旧文件内容。需更新时先移走旧文件。单任务最长 6 小时，遇错停止该链接，保留已完成文件。重启后不会恢复队列，重新发链接即可。下载内容不会自动解压或执行，请在打开前自行检查。

开发测试：安装 requirements.txt 中的依赖后，在插件目录运行 `python -m unittest discover -s tests -v`。测试使用模拟 API 和 AstrBot 事件，不需要真实账号。
