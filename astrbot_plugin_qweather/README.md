# astrbot_plugin_qweather

AstrBot 和风天气（QWeather）通勤与预警助手插件：

- **省市天气查询**：通过配置默认省市或指令指定地区，查询实时天气、未来 3 天预报与当前生效的气象预警；
- **官方气象预警监控**：自动兼容和风天气新版 Weather Alert v1（`/weatheralert/v1/current/{lat}/{lon}`）与经典 Warning v7（`/v7/warning/now`），支持指令查询与后台定时轮询主动私聊提醒（内置接口缓存与 ID + 内容指纹双重持久化去重，严禁重复推送）；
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
   - 在 **设置** 中查看你的专属 **API Host**（形如 `xxxxxx.qweatherapi.com`）；
   - 在 **项目管理 -> 凭据** 中创建 **API Key**（选择 API KEY 凭据）。
2. 在 AstrBot WebUI 插件配置中填写：
   - `api_key`：和风天气 API Key；
   - `api_host`：你的专属 API Host（如 `xxxxxx.qweatherapi.com`；老账号留空将回退 `devapi.qweather.com` / `geoapi.qweather.com`）；
   - `province` / `city`：默认省份与城市/区县（例如 `广东省` / `深圳市`）；
   - `bind_umo`：接收自动私聊推送的会话 UMO（在目标私聊中发送 `/sid` 获取，或直接在私聊里发送 `/天气 绑定`）；
   - `daily_push_time`：默认 `07:00`（可按 `HH:MM` 自定义）；
   - `commute_filter_enabled`：默认 `true`（仅雨/雪/雹/雾/霾/沙尘/强风/预警时推送；关闭后每天必推）。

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

## 运行测试

在仓库根目录执行：

```bash
python -m unittest discover -s astrbot_plugin_qweather/tests -v
```
