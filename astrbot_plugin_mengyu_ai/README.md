# AstrBot 梦羽 AI Studio 生图与改图

基于梦羽 AI Studio（`https://sd.exacg.cc`）开发者 API 的 AstrBot 生图与改图插件。支持 15 个图片模型切换、完整推理参数控制、Qwen Image Edit 改图与对话连续微调。

> 每次成功调用接口将按梦羽 AI Studio 标准扣除积分，失败不扣费。请妥善保管您的 API Key。

## 功能特性

- **文生图**：`/梦羽 <提示词>`（别名 `/my`、`/mengyu`、`/梦羽生图`）
- **图片编辑**：`/梦羽改图 <提示词>`（别名 `/myedit`、`/梦羽编辑`），默认调用索引 `14`（`Qwen Image Edit2511版`）
- **连续微调**：`/梦羽微调 <提示词>`（别名 `/梦羽继续改`），直接基于上一张生成的网络图片继续编辑
- **模型列表**：`/梦羽 模型` 查看可用模型索引 `0~14`（视频模型 `15~18` 文档标注暂不支持 API）
- **状态自检**：`/梦羽 状态` 查看当前配置、默认参数、并发状态与域名连通性（不调用收费生图接口，不扣积分）
- **Z-Image 智能步数**：使用模型 `13`（`Z-Image`）时默认自动采用文档推荐的 `8` 步（可在配置中关闭或用 `--steps` 覆盖）
- **单次快捷参数**：支持在提示词内随时使用 `--m`、`--neg`、`--w`、`--h`、`--size`、`--ar`、`--steps`、`--cfg`、`--seed`、`--n`、`--img`
- **配置热更新 & 失败冷却回滚**：WebUI 修改配置立即生效，请求失败自动退还冷却时间
- **LLM Tool 支持**：提供 `mengyu_generate_image` 工具，可在自然对话中由大模型自动调用生图

## 安装

1. 将整个 `astrbot_plugin_mengyu_ai` 目录放入 AstrBot 的 `data/plugins/` 目录（或从 GitHub Release 下载 ZIP 在 WebUI 上传安装）。
2. 安装依赖（AstrBot 通常已内置 `httpx`）：

```bash
pip install -r requirements.txt
```

3. 在 AstrBot WebUI 的插件配置页填写 `api_key`（可在 `https://sd.exacg.cc/userinfo` 获取）。

## 指令与快捷参数

| 指令 | 说明 |
|---|---|
| `/梦羽 <提示词>` | 生成图片；消息附带图片、引用图或 `--img` 时自动转为改图 |
| `/梦羽改图 <提示词>` | 使用 Qwen Image Edit（模型 14）编辑图片；未带图时等待 5 分钟补发 |
| `/梦羽微调 <提示词>` | 基于上一张生成的图片继续修改 |
| `/梦羽 模型` | 查看所有模型索引（0~14）及使用备注 |
| `/梦羽 状态` | 查看当前配置、并发与服务可达状态 |
| `/梦羽 帮助` | 查看帮助说明 |

### 快捷参数一览

| 参数 | 示例 | 说明 |
|---|---|---|
| `--m` / `--model` | `--m 13` / `--m qwen` | 指定模型索引（0~14）或别名 |
| `--neg` / `--np` | `--neg "blurry, low quality"` | 指定本次负面提示词 |
| `--w` / `--h` | `--w 768 --h 1024` | 分别指定宽度和高度（64~2048） |
| `--size` / `-s` | `--size 1024x1024` | 同时指定宽高（64~2048） |
| `--ar` | `--ar 16:9` / `--横屏` / `--竖屏` / `--方图` | 按常见比例设置宽高 |
| `--steps` | `--steps 8` | 采样步数（1~50） |
| `--cfg` | `--cfg 7.0` | CFG 引导强度（1.0~10.0） |
| `--seed` | `--seed 12345` | 随机种子（-1 为随机） |
| `--n` / `-n` | `--n 2` | 生成数量（1~4，按次调用接口） |
| `--img` / `--image` | `--img https://example.com/a.jpg` | 直接指定 `image_source` 原图 URL |

## 可用模型索引

| 索引 | 模型名称 | 类型 |
| --- | --- | --- |
| 0 | Miaomiao Harem vPred Dogma 1.1 | 图片生成 |
| 1 | MiaoMiao Pixel 像素 1.0 | 图片生成 |
| 2 | NoobAIXL V1.1 | 图片生成 |
| 3 | illustrious_pencil 融合 | 图片生成 |
| 4 | `[全新模型]one_obsession` | 图片生成 |
| 5 | `[全新模型]MiaoMiao RealSkin EPS 1.3` | 图片生成 |
| 6 | `[全新模型]MiaoMiao RealSkin vPred 1.1` | 图片生成 |
| 7 | `[新服开放]MiaoMiao RealSkin vPred 1.0` | 图片生成 |
| 8 | `[全新模型]Wainsfw illustrious v17` | 图片生成 |
| 9 | `[全新模型]Wainsfw illustrious v16` | 图片生成 |
| 10 | `[新服开放]Wainsfw illustrious v15` | 图片生成 |
| 11 | `[新服开放]MiaoMiao Harem 1.75` | 图片生成 |
| 12 | `[新服开放]MiaoMiao Harem 1.6G` | 图片生成 |
| 13 | `[自然语言文生图]Z-Image`（推荐 8 步） | 图片生成 |
| 14 | `Qwen Image Edit2511版`（需 `image_source` URL） | 图片编辑 |
| 15~18 | 视频生成模型 | 暂不支持 API |

## 关于 Qwen Image Edit 原图 URL 的说明

梦羽 AI Studio 的 `Qwen Image Edit2511版`（模型 14）通过 JSON 字段 `image_source` 接收**可公网访问的原图 URL**：

1. 当聊天平台消息中的图片或引用图片本身带有公网图链（如 QQ / OneBot 等常见平台），插件会自动提取该 URL 传入 `image_source`。
2. 也可以在指令中直接传入 `--img https://example.com/input.jpg`，或在等待补发图阶段直接发送图片链接。
3. 使用 `/梦羽` 生成的图片若服务端返回了公网 URL，后续可直接通过 `/梦羽微调` 或回复 `用上一张` 连续编辑。
4. 若当前平台仅提供了本地/内网临时图片路径而无公网 URL，插件会明确提示需要公网图链。

## 测试

```bash
python -m unittest discover -s tests -t . -v
```
