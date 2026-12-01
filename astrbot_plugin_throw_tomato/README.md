# astrbot_plugin_throw_tomato（扔番茄）

发送「扔番茄」后回复「上图！」，并在你随后发送的图片中心随机位置 P 上番茄图返回。

## 交互流程

1. 用户发送：`扔番茄`（也支持 `/扔番茄`）
2. 机器人回复：`上图！`
3. 用户发送一张图片（支持静态图 PNG/JPG/WEBP/BMP 与 GIF 动图；也支持发送「取消」退出等待，或直接发送「扔番茄」附带/引用图片）
4. 机器人在图片中心附近随机位置贴上番茄图并返回处理后的图片

## 配置项

可在 AstrBot WebUI 插件配置中调整：

- `allow_group`：是否允许在群聊中使用（默认开启）
- `pending_timeout_seconds`：回复「上图！」后等待发图的超时时间，默认 180 秒
- `tomato_scale_min` / `tomato_scale_max`：番茄相对底图短边的缩放比例范围（默认 `0.32` ~ `0.48`）
- `center_offset_ratio`：番茄中心点围绕底图正中心的随机偏移比例（默认 `0.18`）
- `random_rotate`：是否随机微调番茄旋转角度（默认开启）
- `image_retention_hours`：临时成图在插件数据目录的保留时长（默认 24 小时）

## 依赖

- `Pillow>=9.0`
