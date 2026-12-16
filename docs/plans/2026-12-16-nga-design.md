# NGA 帖子预览 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** AstrBot 收到 NGA 链接后依次发送主楼卡片、主楼配图、带楼层的高赞回复。

**Architecture:** 消息入口只提取数字 tid，使用固定论坛地址读取数据，独立解析模块处理 BBCode 和回帖排序。用本地 Pillow 排版，避免远程渲染服务接触登录可见内容。

**Tech Stack:** Python、AstrBot 4、aiohttp、Pillow。

---

以下路径均相对 astrbot_plugin_nga_preview/。

1. 创建 metadata.yaml、_conf_schema.json、requirements.txt：声明插件、Cookie、热评数量、分页预算和字体。
2. 创建 nga.py：解析首页和后续页，按楼层去重、得分降序排列；附件仅从指定 CDN 获取且不携带 Cookie。
3. 创建 card.py 和 main.py：绘制卡片、逐图发送，失败时保留后续内容，最后发纯文字。
4. 创建 README.md 记录配置与限制。按需求跳过自测，提交并推送当前分支。
