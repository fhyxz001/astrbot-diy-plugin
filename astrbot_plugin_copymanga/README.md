# astrbot_plugin_copymanga

AstrBot 的拷贝漫画搜索与下载插件。

第一版只做两件事：

- 在私聊中搜索漫画；
- 把章节图片下载到配置的本地目录。

不支持群聊、收藏夹、订阅更新、PDF 打包或把文件直接发回聊天；每话下载完成后默认打包为 `.zip`。

## 功能

- `/cp 搜索 <关键词> [页码]`：搜索漫画（支持翻页，搜索后可直接回复 `下一页`、`详情1`、`目录1`、`下载1`）。
- `/cp 详情 <目标>`：查看漫画的可用分组（如连载 `default` / 单行本 `tankobon`）、章节总数和最新章。
- `/cp 目录 <目标> [分组] [页码]`：分页浏览指定分组的章节序号与标题，方便精准挑选章节。
- `/cp 下载 <目标> [分组:][latest|all|序号|范围]`：支持中文名加范围（如 `/cp 下载 葬送的芙莉莲 1-5`）及指定分组（如 `/cp 下载 1 tankobon:all`），支持断点续传与跳过已完整下载的章节。
- `/cp 状态`：查看当前会话下载进度、账号池可用状态与当前生效配置。
- `/cp 取消`：随时中止当前会话正在进行的批量下载任务。
- `/cp 帮助`：查看命令说明。
- 支持中文命令前缀别名 `/拷贝`、`/拷贝漫画`，以及 WebUI 配置热更新。

示例：

```text
/cp 搜索 迷宫饭
/cp 详情 1
/cp 下载 1
/cp 下载 1 3
/cp 下载 1 all
/cp 下载 https://www.mangacopy.com/comic/xxxx
/cp 下载 https://www.mangacopy.com/comic/xxxx/chapter/yyyy
```

## 安装

1. 把整个 `astrbot_plugin_copymanga` 目录放到 AstrBot 的 `data/plugins/` 下。
2. 在 AstrBot WebUI 的插件页重载插件。
3. 插件会读取同目录下的 `requirements.txt` 安装 `httpx`。

目录结构：

```text
data/plugins/astrbot_plugin_copymanga/
├── main.py
├── metadata.yaml
├── _conf_schema.json
├── requirements.txt
├── core/
└── tests/
```

## 配置

在 AstrBot WebUI 的插件配置中修改：

| 配置 | 默认值 | 说明 |
|---|---|---|
| `download_dir` | 空 | 下载根目录。留空时使用 `data/plugin_data/astrbot_plugin_copymanga/downloads`；相对路径相对于 AstrBot 根目录 |
| `api_domain` | `api.copy202601.com` | 拷贝漫画 API 域名，不要带 `https://` |
| `img_concurrency` | 8 | 图片下载并发数 |
| `max_accounts` | 5 | 自动注册账号池上限 |
| `max_chapters_per_task` | 0 | 单次下载最多章节数，0 表示不限制 |
| `request_timeout` | 15 | API 请求超时秒数 |
| `chapter_delay_ms` | 300 | 批量下载章节间请求间隔（毫秒），降低风控概率 |
| `image_quality` | `high` | `high`（优先 1500x，404 自动回退原图）或 `original` |
| `pack_zip` | `true` | 每话下载完成后打包为 `<序号 章节名>.zip`，便于漫画阅读器直接识别 |
| `keep_chapter_dir` | `false` | 打包 ZIP 后是否保留原图片子文件夹（默认删除以避免阅读器重复扫描） |
| `custom_username` / `custom_password` | 空 | （可选）自定义拷贝漫画账号，填写后优先于自动注册账号池 |

下载目录示例（默认 `pack_zip = true`）：

```text
<download_dir>/
└── 漫画名/
    ├── 0011 第11话.zip
    └── 0012 第12话.zip
```

若关闭 `pack_zip`（或开启 `keep_chapter_dir`），则会保留图片子文件夹：

```text
<download_dir>/
└── 漫画名/
    └── 0012 第12话/
        ├── 001.webp
        ├── 002.webp
        └── ...
```

## 账号说明

插件默认会自动注册账号并维护账号池，用于获取章节图片列表。账号信息保存在：

```text
data/plugin_data/astrbot_plugin_copymanga/accounts.json
```

遇到 HTTP 210 风控时，插件会把当前账号冷却 60 秒并尝试切换其他账号。账号池达到上限且全部受限时，会提示稍后重试。

`accounts.json` 中包含自动注册的用户名和密码，请勿公开或上传该文件。

## 限制

- 仅支持私聊；群聊消息会直接被拒绝。
- 只下载默认分组的最新章、指定章节或全部章节，不提供章节目录浏览。
- 下载的是原始图片格式（通常是 WebP/JPEG），不做格式转换。
- 不发送图片或文件到聊天，只保存到本地目录。
- 拷贝漫画接口域名、版本头或风控策略变化时，插件可能需要同步更新。

## 免责声明

本插件仅用于学习与个人备份，请遵守目标网站的服务条款和当地法律法规。请勿用于传播盗版内容或商业用途。自动注册账号可能带来账号或 IP 风险，请自行评估。

## 许可证

本项目基于 [lanyeeee/copymanga-downloader](https://github.com/lanyeeee/copymanga-downloader) 的接口逻辑移植，原项目使用 MIT License。相关版权声明保留在 [LICENSE](LICENSE) 中。
