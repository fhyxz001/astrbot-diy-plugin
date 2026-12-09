# astrbot_plugin_qweather

AstrBot 和风天气（QWeather）通勤与预警助手插件：

- **省市天气查询**：通过配置默认省市或指令指定地区，查询实时天气、未来 3 天预报与当前生效的气象预警；
- **对接 2026 版官方接口**：GeoAPI v2 城市搜索（`/geo/v2/city/lookup`）、Weather v1 实时与每日预报（`/weather/v1/current|daily/{lat}/{lon}`）、Weather Alert v1 实时预警（`/weatheralert/v1/current/{lat}/{lon}`），使用专属 API Host + `X-QW-Api-Key` 请求头认证；
- **官方气象预警监控**：定时轮询 Weather Alert v1 接口，支持指令查询与后台定时轮询主动私聊提醒（内置接口缓存与 ID + 内容指纹双重持久化去重，严禁重复推送）；
- **晚间次日恶劣天气提前预警**：每天 `18:00`（可配置）起检测**第二天**是否存在雨、雪、冰雹、雾、霾、沙尘、强风等影响通勤的天气，命中则提前发送一次私聊提醒（按目标日期缓存去重，绝不重复预警）；
- **凌晨免打扰时段**：默认 **`02:00` ~ `07:00`**（晚上两点之后）严禁任何主动私聊推送；
- **每日早 7 点通勤天气私聊推送**：每天早上 `07:00`（时间、时区可配置）检查当日天气。**晴天、阴天、多云等平稳天气静默跳过，仅在雨天、雪天、冰雹、雾天、霾、沙尘、强风或存在气象预警等影响通勤的天气时才主动发送私聊提醒**（也可关闭过滤改为每日必推）。

## 目录结构

```text
astrbot_plugin_qweather/
├── __init__.py
├── main.py             # 插件主入口、指令、定时任务与预警轮询
├── metadata.yaml       # 插件元数据
├── _conf_schema.json   # AstrBot WebUI 配置 Schema
├── requirements.txt    # 依赖声明 (httpx)
├── README.md
├── core/
│   ├── __init__.py
│   ├── client.py       # 和风天气异步 HTTP 客户端
│   ├── commute.py      # 通勤天气判定与文案格式化
│   ├── models.py       # 数据模型
│   ├── state.py        # 持久化状态（每日推送记录、预警去重、私聊绑定）
│   └── utils.py        # 配置解析、省市地区拆分、时间工具
└── tests/
```

## 快速配置

1. 前往 [和风天气控制台](https://console.qweather.com/)：
   - 在 **设置** 中查看你的专属 **API Host**（形如 `xxxxxx.qweatherapi.com`，**必填**）；
   - 在 **项目管理 -> 凭据** 中创建 **API Key**（选择 API KEY 凭据）。
2. 在 AstrBot WebUI 插件配置中填写：
   - `api_key`：和风天气 API Key；
   - `api_host`：你的专属 API Host（如 `xxxxxx.qweatherapi.com`）。旧版公共域名
     `devapi.qweather.com` / `api.qweather.com` / `geoapi.qweather.com` 已停止服务，留空将无法查询；
   - `province` / `city`：默认省份与城市/区县（例如 `广东省` / `深圳市`）；
   - `bind_umo`：接收自动私聊推送的会话 UMO（在目标私聊中发送 `/sid` 获取，或直接在私聊里发送 `/天气 绑定`）；
   - `daily_push_time`：默认 `07:00`（可按 `HH:MM` 自定义）；
   - `commute_filter_enabled`：默认 `true`（仅雨/雪/雹/雾/霾/沙尘/强风/预警时推送；关闭后每天必推）。

## 接口说明

| 用途 | 请求路径 | 认证 |
| :--- | :--- | :--- |
| 城市搜索 | `GET https://{api_host}/geo/v2/city/lookup` | `X-QW-Api-Key` |
| 实时天气 | `GET https://{api_host}/weather/v1/current/{lat}/{lon}?localTime=true&lang=zh` | `X-QW-Api-Key` |
| 每日预报（3 天） | `GET https://{api_host}/weather/v1/daily/{lat}/{lon}?days=3&localTime=true&lang=zh` | `X-QW-Api-Key` |
| 实时预警 | `GET https://{api_host}/weatheralert/v1/current/{lat}/{lon}?localTime=true&lang=zh` | `X-QW-Api-Key` |

> 旧版 WebAPI v7 的 `/v7/warning/now` 已于 2026-10-01 停服，`/v7/weather/now`、`/v7/weather/{days}` 也已进入弃用周期（2027-06-01 停服），插件已全部迁移至 v1 接口。

## 指令一览

| 指令 | 说明 |
| :--- | :--- |
| `/天气` | 查询默认地区（或当前私聊绑定地区）实时天气、3 天预报与预警 |
| `/天气 广东省 深圳市` | 查询指定省市的天气（也支持 `/天气 北京`、`/天气 浙江杭州`） |
| `/天气预警 [省 市]` | 单独查询官方气象灾害预警（别名 `/预警`、`/天气 预警`） |
| `/天气 绑定 [省 市]` | 在私聊中订阅每日通勤天气提醒与预警推送 |
| `/天气 解绑` | 取消当前私聊的订阅 |
| `/天气 状态` | 查看 API 配置、推送时间、过滤策略与当前会话 UMO |
| `/天气 测试推送 [强制]` | 立即执行一次早间推送检查（加 `强制` 可跳过晴阴过滤预览推送样式） |
| `/天气 帮助` | 查看帮助信息 |

## 常见问题

### 403 `SECURITY RESTRICTION`（Request is denied by security restriction settings）

说明 API Key 与专用 Host 本身是有效的，但**凭据在控制台启用了「安全限制」**，当前请求不满足限制：

- **应用限制-网址限制**：Python 后端请求不带 `Referer`，一旦为凭据配置网址白名单，插件的所有请求都会被拒绝。请留空该限制，或改用 **IP 限制** 并加入运行 AstrBot 的机器公网 IP（动态 IP 需同步更新）。
- **API 限制**：确认已勾选 `GeoAPI`、`天气预报`、`天气预警`，或关闭该限制。

设置路径：[控制台-项目管理](https://console.qweather.com/project) → 选择项目 → 选择凭据 → 向下滑动至「应用限制 / API 限制」。

### 403 `Invalid Host`

`api_host` 与控制台分配的专属 Host 不一致（多写/漏写子域、误用旧公共域名），请到 [控制台-设置](https://console.qweather.com/setting) 重新复制。

## 运行测试

在仓库根目录执行：

```bash
python -m unittest discover -s astrbot_plugin_qweather/tests -v
```
