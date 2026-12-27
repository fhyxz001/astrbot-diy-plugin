# astrbot_plugin_qweather

> 插件目录名沿用历史名称，实际数据源已切换为 **高德天气**。

AstrBot 高德天气通勤助手插件：

- **省市天气查询**：通过配置默认省市或指令指定地区，查询实况天气与未来 3 天预报；
- **对接高德 Web 服务 API**：地理编码（`/v3/geocode/geo`）、行政区域兜底（`/v3/config/district`）、天气查询（`/v3/weather/weatherInfo`，`extensions=base|all`），通过 `key` 查询参数认证；
- **每日早 7 点通勤天气私聊推送**：每天早上 `07:00`（时间、时区可配置）检查当日天气。**晴天、阴天、多云等平稳天气静默跳过，仅在雨天、雪天、冰雹、雾天、霾、沙尘、强风等影响通勤的天气时才主动发送私聊提醒**（也可关闭过滤改为每日必推）；
- **晚间次日恶劣天气提前提醒**：每天 `18:00`（可配置）起检测**第二天**是否存在雨、雪、冰雹、雾、霾、沙尘、强风等影响通勤的天气，命中则提前发送一次私聊提醒（按目标日期缓存去重，绝不重复提醒）；
- **AI 人格化润色（v2.1.0 新增）**：`/天气` 查询回复与每日通勤、晚间次日推送文案会结合 AstrBot **当前人格**调用聊天模型润色为自然口语化播报；润色过程中严格校验关键数值（温度、风力、湿度、降水、能见度）不得丢失，模型缺失、超时或校验失败时**自动回退原始模板文案**，不影响任何推送；可在配置中指定润色使用的模型 ID 与人格 ID（均留空则跟随目标会话），并支持超时设置；
- **凌晨免打扰时段**：默认 **`02:00` ~ `07:00`** 严禁任何主动私聊推送。

> 高德天气 API 不提供气象灾害预警数据，因此 v2.0.0 起已移除预警查询与预警轮询推送功能。

## 目录结构

```text
astrbot_plugin_qweather/
├── __init__.py
├── main.py             # 插件主入口、指令与定时任务
├── metadata.yaml       # 插件元数据
├── _conf_schema.json   # AstrBot WebUI 配置 Schema
├── requirements.txt    # 依赖声明 (httpx)
├── README.md
├── core/
│   ├── __init__.py
│   ├── client.py       # 高德天气异步 HTTP 客户端
│   ├── commute.py      # 通勤天气判定与文案格式化
│   ├── models.py       # 数据模型
│   ├── polisher.py     # 天气文案 AI 润色（人格解析、事实校验、超时回退）
│   ├── state.py        # 持久化状态（每日推送记录、次日提醒去重、私聊绑定）
│   └── utils.py        # 配置解析、省市地区拆分、时间工具
└── tests/
```

## 快速配置

1. 前往 [高德开放平台控制台](https://console.amap.com/dev/key/app)：
   - 「应用管理 → 我的应用」创建应用（或使用已有应用）；
   - 点击「添加 Key」，**服务平台必须选择「Web服务」**；
   - 如需更高安全性，可配置 IP 白名单（填入运行 AstrBot 机器的出口 IP）。
2. 在 AstrBot WebUI 插件配置中填写：
   - `amap_key`：上一步创建的高德 Web 服务 Key（必填）；
   - `province` / `city`：默认省份与城市/区县（例如 `广东省` / `深圳市`）；
   - `bind_umo`：接收自动私聊推送的会话 UMO（在目标私聊中发送 `/sid` 获取，或直接发送 `/天气 绑定`）；
   - `daily_push_time`：默认 `07:00`（可按 `HH:MM` 自定义）；
   - `commute_filter_enabled`：默认 `true`（仅雨/雪/雹/雾/霾/沙尘/强风时推送；关闭后每天必推）。

## 接口说明

| 用途 | 请求路径 | 认证 |
| :--- | :--- | :--- |
| 地理编码（名称 → adcode/经纬度） | `GET https://restapi.amap.com/v3/geocode/geo?address={省市区}` | `key` |
| 行政区域（兜底查询 adcode） | `GET https://restapi.amap.com/v3/config/district?keywords={城市}&subdistrict=0` | `key` |
| 实况天气 | `GET https://restapi.amap.com/v3/weather/weatherInfo?city={adcode}&extensions=base` | `key` |
| 每日预报 | `GET https://restapi.amap.com/v3/weather/weatherInfo?city={adcode}&extensions=all` | `key` |

- 高德接口成功时返回 `status == "1"`，失败时 HTTP 仍为 200，插件按 `infocode` 给出可操作的中文提示；
- 城市入参为 **adcode**，插件会先用地理编码解析用户输入的中文省市，并对地理编码结果做 24 小时缓存；
- 天气结果按 `api_cache_minutes` 缓存，减少配额消耗。

## 指令一览

| 指令 | 说明 |
| :--- | :--- |
| `/天气` | 查询默认地区（或当前私聊绑定地区）实况天气与 3 天预报 |
| `/天气 广东省 深圳市` | 查询指定省市的天气（也支持 `/天气 北京`、`/天气 浙江杭州`） |
| `/天气 绑定 [省 市]` | 在私聊中订阅每日通勤天气提醒 |
| `/天气 解绑` | 取消当前私聊的订阅 |
| `/天气 状态` | 查看高德 Key 配置、推送时间与过滤策略 |
| `/天气 测试推送 [强制]` | 立即执行一次早间推送检查（加 `强制` 可跳过晴阴过滤预览推送样式） |
| `/天气 帮助` | 查看帮助信息 |

## 常见问题

### 返回 `10001 INVALID_USER_KEY`

Key 不正确/过期，或复制时多了空格；请重新复制 **Web服务** 类型的 Key。

### 返回 `10002 SERVICE_NOT_AVAILABLE` / `10009 USERKEY_PLAT_NOMATCH`

Key 的「服务平台」不是 **Web服务**（例如创建成了 Web端(JS API)、iOS、Android），或者 Key 未开通天气查询/地理编码服务。请重新创建 Web服务 Key。

### 返回 `10005 INVALID_USER_IP`

Key 配置了 IP 白名单，但运行 AstrBot 的机器出口 IP 不在名单内。请在控制台补充 IP 或清空白名单。

### 返回 `10003` / `10004`

超出日调用量或并发限制，插件已内置缓存，可将 `api_cache_minutes` 调大以降低请求量。

### 海外城市查询不到

高德天气仅覆盖中国境内，海外地区会返回「未找到地区」。

## 运行测试

在仓库根目录执行：

```bash
python -m unittest discover -s astrbot_plugin_qweather/tests -v
```
