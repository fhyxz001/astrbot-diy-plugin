# 漫库速查 astrbot_plugin_mangalib

AstrBot 插件：查询本地漫画库情况。通过调用漫画库服务的 `/api/folders` 接口，在对话中随时查看漫画库概览或搜索指定漫画。

## 功能

- **概览**：漫画库目录、总条目数、总大小、体积最大前 10
- **搜索**：按名称关键词搜索（不分大小写，兼容含空格的名称）
- **自然语言触发**：消息中出现「本地漫画 / 漫画库 / 漫画列表」关键词时自动查询；消息中带书名号时自动提取为搜索词

## 安装

方式一：在 AstrBot WebUI 的插件安装页，使用 Git 仓库地址安装：

```
https://gitee.com/hexbkyoma/astrbot_plugin_mangalib.git
```

方式二：手动克隆到 AstrBot 的 `data/plugins/` 目录后重启：

```bash
git clone https://gitee.com/hexbkyoma/astrbot_plugin_mangalib.git
```

## 配置

安装后在 WebUI → 插件管理 → 漫库速查 中配置：

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| baseurl | 漫画库查询 API 地址，插件将请求 `{baseurl}/api/folders` | `http://127.0.0.1:518` |

## 使用方法

### 命令方式

| 命令 | 说明 |
| --- | --- |
| `/manga` | 查看漫画库概览（目录、数量、总大小、体积前 10） |
| `/manga <关键词>` | 按名称搜索，如 `/manga 孤独摇滚` |

### 自然语言方式

在对话中提到关键词即可触发：

- 「看看我的本地漫画」→ 返回概览
- 「查一下漫画库」→ 返回概览
- 「本地漫画里有《孤独摇滚》吗」→ 搜索「孤独摇滚」（支持 `《》「」『』""` 包裹的搜索词）

> 提示：私聊可直接触发；群聊默认需要唤醒前缀（如 `/看看我的本地漫画`）或 @机器人，也可在 AstrBot 设置中调整唤醒方式。

## 接口格式

插件依赖的接口返回示例：

```json
{
    "ok": true,
    "dir": "/vol1/1000/Manga",
    "count": 129,
    "total_bytes": 99104576232,
    "folders": [
        {
            "name": "漫画名",
            "path": "/vol1/1000/Manga/漫画名",
            "size_bytes": 4963286318
        }
    ]
}
```
