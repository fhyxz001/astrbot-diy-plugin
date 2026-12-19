# 丛雨混合漫画搜索 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 私聊通过命令、短句或 LLM 工具使用同一组搜索和换源规则。

**Architecture:** 在工具箱入口之下增加联动层；搜索结果转交原模块维护编号，不模拟用户消息。按来源逐个等待，仅在无结果、异常或显式换源时继续，保留权限检查。

**Tech Stack:** Python 3.11、AstrBot 4、asyncio、ZIP 离线集成测试。

---

### Task 1: 路由与数据契约
- 创建 `murasame/check_linkage.py`，对打包后的 `Murasame` 注入模拟 API；先运行 `py -3.11 murasame/check_linkage.py`，预期缺少联动入口。
- 创建 `murasame/linkage.py`，本地仅提示匹配目录，默认梓喵优先，连载可优先拷贝，盘搜可选只读；同一用户新请求淘汰过期响应。提取 `astrbot_plugin_copymanga/main.py` 的格式化与缓存逻辑，复用原有结果序号。
- 修改 `murasame/entry.py.in` 接入命令、工具、换源、原生后续动作。测试首源命中不再查、空结果与异常切换、群聊隔离、过期和任务切换。

### Task 2: 配置与交付
- 在 `murasame/build.py`、`murasame/views/设置/app.js` 加入开关，更新 `murasame/metadata.yaml` 和 `murasame/README.md`。
- `py -3.11 murasame/build.py` 后依次运行 `py -3.11 murasame/check_linkage.py`、`py -3.11 murasame/check_modules.py`、`py -3.11 murasame/check_rank.py`、`py -3.11 murasame/check_settings.py`。预期 13 模块加载、会话路由和设置验证通过。保留工作区改动，不提交。
