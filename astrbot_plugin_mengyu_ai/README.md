# AstrBot 梦羽 AI Studio 自然语言生图与改图

基于梦羽 AI Studio（`https://sd.exacg.cc`）开发者 API 的 AstrBot 绘图插件。你可以直接用中文描述想画的内容，或者让聊天 AI 在对话中自动调用；插件负责选择模型、转换提示词、补充参数并发送图片。

> 每次成功调用梦羽接口将按梦羽 AI Studio 标准扣除积分，失败不扣费；提示词预览和「转换」不调用梦羽生图接口。请妥善保管 API Key。

## 最简用法

安装并在插件配置中填写 `api_key` 后，开启 AstrBot 的对话模型工具调用，直接对机器人说：

> 画一张穿女仆装的丛雨，在咖啡厅里端着红茶

或者发送指令：

```text
/梦羽 穿女仆装的丛雨，在咖啡厅里端着红茶
```

你不需要指定模型、英文标签或采样参数，也不需要进入向导。插件会：

1. 匹配角色词典（如「丛雨」），识别画风、人数与画幅意图；
2. 选择推荐模型，把中文描述转为该模型适用的英文 Danbooru 标签、自然语言或改图指令；
3. 自动补全模型质量词、风格词、负面词，并应用推荐分辨率、步数与 CFG；
4. 提交梦羽 API 并直接发送图片。

只想看提示词、不立刻出图时，用 `/梦羽 转换 <描述>`：会生成预览，回复「生成」提交绘图、「扩写」提高创意等级、「取消」退出。默认只有预览会等待确认；如开启 `confirm_generation`，每次实际绘图前也会先预览。

### 对话中让 AI 自动画

`mengyu_generate_image` 工具只要求聊天模型传入你的原始描述。聊天 AI 不需要输出英文标签、质量词或参数；插件内部独立调用 AstrBot 已接入的聊天模型完成转换，不继承聊天人格，也不会把转换请求写入对话历史。

- 在故事/聊天中说「画你穿女仆装」时，把 `persona_character` 填成对应的角色名（如「丛雨」），插件会把指代替换为角色名再交给词典和转换流程。
- 修改刚生成的图片时，只需接着说「把背景换成夜景，其余不变」，由聊天 AI 选择工具的 `edit` 动作；插件走 Qwen Image Edit。
- 插件会阻止同一消息内重复提交同一个绘图请求；一次生成多张只转换一次提示词。
- 需要手动选择模型或方向时，发送 `/梦羽`（或 `/梦羽 向导 <描述>`）进入原有创作向导；`/梦羽 模型` 仍可查看索引。

## 智能提示词引擎

| 模型类型 | 转换方式 | 质量词/风格词由插件处理 |
|---|---|---|
| 二次元（`danbooru`） | 单行英文 Danbooru 标签，逗号分隔；人数 → 角色名 → 外貌 → 服装 → 动作/表情 → 构图 → 场景/光线 | 是 |
| Pixel（模型 2） | 简洁像素画标签 | 追加 `pixel art`，不追加摄影类负面词 |
| illustrious_pencil（模型 4） | 手绘/淡彩标签 | 追加 `pencil drawing, sketch, watercolor` |
| Moss Image（模型 13） | 自然语言摄影/场景描述 | 不追加 |
| Z-Image（模型 14） | 精炼中文自然语言，保留指定文字逐字不变 | 不追加 |
| Qwen Image Edit（模型 15） | 只写修改范围和必须保持不变的部分 | 不追加；步数/CFG 用预设 |
| 视频（模型 16/17） | 连续中文动态描述（开发者 API 当前不开放生成） | — |

- **质量词与负面词不会让 LLM 生成**：转换提示词明确禁止它们，输出后还会被本地规则再过滤；模型专属前缀和负面词由 `core/prompt_profiles.py` 与 `custom_profiles` 管理。
- **已经写好的英文标签**：`detect_tags` 开启时会跳过转换，仍会做去重、统一格式、冲突检查和预设拼接。
- **标签真实性**：内置 Danbooru 词典（`resources/danbooru.json`，81,191 个标签、17,397 个别名，来自 MIT 许可的 a1111-sd-webui-tagcomplete 数据），提供 `loose` / `standard` / `strict` 三档校验；默认 `standard` 保留合理但未收录的视觉词。可选用 `online_tag_check` 向 Danbooru 批量核对未知标签，默认关闭。
- **冲突处理**：处理 `stand/sit`、长/短发、睁/闭眼、室内/室外、昼夜、构图、背影/正面、发色与瞳色等明显冲突；用户原文明确表达的优先。用户要求替换服装时，角色词典的默认服装会被移除。
- **增强等级** `enhancement_level`：`0` 不调用转换模型；`1` 忠实转换；`2` 智能补全（默认，适度补全服装细节、表情、构图、光线）；`3` 创意扩写。单次用 `--level 0~3` 覆盖，`--raw` 等同于 `--level 0`。
- **自定义模板**：`template_*`、`template_enhancement` 会附加在内置规则之后，可用于补充自己的要求；内置规则始终生效，不能靠模板要求模型输出质量词。
- 转换结果只在内存中按会话、模型、模板、输入等条件短期缓存（30 分钟，最多 128 条），不写入磁盘或对话记录。

### 角色词典

内置 10 个角色（如丛雨、八重神子、初音未来、蕾姆等），包含准确的英文标签、固定外貌标签与可选默认服装。

| 指令 | 说明 |
|---|---|
| `/梦羽 角色列表` | 查看可用角色名 |
| `/梦羽 角色详情 丛雨` | 查看英文标签、特征和推荐模型 |
| `/梦羽 添加角色 名字 \| 英文标签 \| 特征标签1, 特征标签2` | 管理员添加并保存到插件数据目录 |
| `/梦羽 删除角色 名字` | 管理员删除通过指令添加的角色 |

也可以在配置的 `custom_characters` 中粘贴角色词典 JSON。自定义角色与内置词典合并，同名的自定义项优先生效。

### 自动路由与画幅

- **模型路由**：写实/摄影 → 13（`realistic_model`）；中文海报/文字排版 → 14；像素 → 2；水彩/素描/手绘 → 4；唯美插画 → 5；指定 Wainsfw 版本 → 8/9/10；NoobAI、双人/多人/复杂场景 → 3；RealSkin → 0/6/7；Dogma → 1；Harem → 11/12；普通二次元 → `anime_model`（默认 11）。角色词典里的 `preferred_model` 在关键词未命中时参与选择。`custom_routes` 可添加关键词映射。
- **画幅意图**：头像/方形 → 1024×1024；电脑壁纸 → 1344×768；手机壁纸 → 768×1344；横向/风景 → 1216×832；竖向/全身 → 832×1216。像素模型与 Qwen 改图不套用画幅推断；用户显式给出的 `--ar`/`--size`/`--w`/`--h` 始终优先。
- `auto_route`、`auto_aspect`、`auto_quality`、`auto_style`、`auto_negative`、`use_model_presets` 都可单独关闭。

## 指令一览

| 指令 | 说明 |
|---|---|
| `/梦羽 <描述>` | 自动选模型、转换提示词并绘图，可带快捷参数 |
| `/梦羽 生成提示词 <描述>` | 只生成可直接复制的英文正负面提示词与建议参数，不画图、不扣积分（对话中直接说“帮我生成……提示词”也会自动调用） |
| `/梦羽 转换 <描述>` / `/梦羽 预览 <描述>` | 只生成提示词预览，不消耗梦羽生图额度 |
| `/梦羽 向导 [描述]` | 进入原来的人工向导：方向 → 生图/改图/出视频 → 模型 |
| `/梦羽` 或直接说「梦羽」 | 进入人工创作向导 |
| `/梦羽 模型` | 查看 0~17 号模型的名称、方向与推荐参数 |
| `/梦羽 代理` | 检测当前代理、Cloudflare 穿透与 HF 图床连通性（0 积分）；加 `实测`（如 `/梦羽 代理 实测`）可用模型 0 试画 1 张验证 ZeroGPU 额度 |
| `/梦羽 状态` | 查看当前配置、代理环境、并发和连通性（不扣额度） |
| `/梦羽 帮助` | 查看帮助（别名 `/my`、`/mengyu`） |
| `/梦羽改图 <要求>` | 用 Qwen Image Edit（模型 15）修改图片；可附带图片、引用图或 `--img URL`，缺图时等待 5 分钟 |
| `/梦羽微调 <要求>` | 基于上一张生成结果的公网链接继续修改 |
| `/梦羽 重画` | 用上次的最终提示词和参数重新生成，随机种子 |
| `/梦羽 复现` | 用上次返回的种子和相同输入请求复现 |
| `/梦羽 换模型 <索引或别名>` | 按上次的原始描述换一个生图模型重新转换并生成 |
| `/梦羽 提示词` / `/梦羽 原文` / `/梦羽 参数` | 查看上次的最终正负面提示词 / 原始描述 / 模型与采样参数 |
| `/梦羽 清除` | 清除当前用户在会话内的绘图记忆、预览和上一张关联 |

### 快捷参数

| 参数 | 示例 | 说明 |
|---|---|---|
| `--m` / `--model` | `--m 14` / `--m z-image` / `--m qwen` | 指定模型索引（0~15）或别名，跳过自动选模 |
| `--neg` / `--np` | `--neg "blurry, low quality"` | 本次负面提示词；完全覆盖默认和模型预设 |
| `--level` | `--level 0`~`3` | 本次创意增强等级；`--raw` 等同于 0 |
| `--w` / `--h` | `--w 768 --h 1024` | 宽高（64~2048） |
| `--size` / `-s` | `--size 1024x1024` | 同时指定宽高 |
| `--ar` | `--ar 16:9` / `--横屏` / `--竖屏` / `--方图` | 常用比例或画幅简称 |
| `--steps` | `--steps 8` | 采样步数（1~50） |
| `--cfg` | `--cfg 7.0` | CFG（1.0~10.0） |
| `--seed` | `--seed 12345` | 随机种子（-1 为随机） |
| `--n` / `-n` | `--n 2` | 张数（1~4，每张调用一次接口） |
| `--img` / `--image` | `--img https://example.com/a.jpg` | 指定改图的 `image_source` 公网 URL |

### 绘图记忆

每次成功绘图后，按「会话 + 发送者」在内存中保存本次的原始描述、最终提示词、种子、来源图与关键参数，默认 30 分钟有效（`memory_minutes`、`enable_memory` 可调）。其他人的同名指令不会读取到你的记录。记忆只存于内存，重启 AstrBot 后清空。

## 模型预设

默认开启 `use_model_presets`，优先级为 **单次参数 > 模型预设 > 全局配置**。关闭后恢复全局 `width/height/steps/cfg` 与默认负面词，不再补模型词。

| 索引 | 尺寸 | 步数 | CFG | 质量/风格词 |
|---|---|---|---|---|
| 0、1、5、6、7、11、12 | 832×1216 | 28 | 5（1、7 为 4.5；5、6、11、12 为 5.5） | `masterpiece, best quality` |
| 2 | 512×512 | 25 | 6 | `pixel art` |
| 3 | 832×1216 | 28 | 5.5 | `masterpiece, best quality, newest, absurdres` |
| 4 | 832×1216 | 28 | 5 | `pencil drawing, sketch, watercolor` |
| 8、9、10 | 832×1216 | 28 | 5 | 无 |
| 13 | 1024×1024 | 30 | 5 | 无 |
| 14 | 1024×1024 | 8（`z_image_auto_steps`） | 全局 | 无 |
| 15 | 跟随原图 | 25 | 4.5 | 无 |

- 负面词按模型配置：RealSkin 组、二次元/Harem 组、NoobAI 组、像素组、Wainsfw 精简组等；用户明确的「文字/海报」「景深/虚化」等意图会自动从对应自动负面词中排除冲突项。
- 若 `default_negative_prompt` 非空，它始终作为基础负面词附加；模型负面词中与正面词冲突的条目不会加入。
- Qwen 改图读取公网原图文件头（最多 256 KiB、超时 5 秒、不跟随跳转、限公网地址）以匹配尺寸，在 64~2048 内按比例缩放；读不到时回退全局尺寸并提示，显式指定宽高时不探测。

## 可用模型索引（与官网当前下拉框一致）

| 索引 | 模型名称 | 类型/方向 |
| --- | --- | --- |
| 0 | MiaoMiao RealSkin Anima v1.1 | 二次元/插画系，偏真实皮肤质感 |
| 1 | MiaoMiao Harem vPred Dogma 1.1 | 二次元/插画系，vPred，低 CFG |
| 2 | MiaoMiao Pixel 像素 1.0 | 二次元/插画系，像素风 |
| 3 | NoobAIXL V1.1 | 二次元/插画系，提示词理解强 |
| 4 | illustrious_pencil 融合 | 二次元/插画系，铅笔手绘 |
| 5 | one_obsession | 二次元/插画系，唯美插画 |
| 6 | MiaoMiao RealSkin EPS 1.3 | 二次元/插画系，RealSkin EPS |
| 7 | MiaoMiao RealSkin vPred 1.1 | 二次元/插画系，RealSkin vPred |
| 8 | Wainsfw illustrious v17 | 二次元/插画系，推荐版本 |
| 9 | Wainsfw illustrious v16 | 二次元/插画系，旧版 |
| 10 | Wainsfw illustrious v15 | 二次元/插画系，旧版 |
| 11 | MiaoMiao Harem 1.75 | 二次元/插画系，默认二次元模型 |
| 12 | MiaoMiao Harem 1.6G | 二次元/插画系 |
| 13 | Moss Image | 写实/通用系，默认写实模型 |
| 14 | Z-Image | 写实/通用系，8 步，中文自然语言 |
| 15 | Qwen Image Edit2511版 | 改图专用（需 `image_source` URL） |
| 16 | rpwan2.2-14B-fast 视频（新年贺庆版，5秒） | 视频系；开发者 API 暂不支持 |
| 17 | rpwan2.2-14B-fast 视频（动态加强-实验性，5秒） | 视频系；开发者 API 暂不支持 |

视频建议先生成满意的首帧再到官网做 5 秒图生视频：人物特写用 16 更稳，大动作用 17（脸部可能变形）。

## 创作向导流程（人工模式）

1. **方向**：回复 `1` / `二次元`、`2` / `写实`、`3` / `视频`、`4` / `提示词优化`（纯英文润色，不画图不扣积分；支持多轮微调，满意后也可直接回复 `生成` 出图）。
2. **操作**：回复 `1` / `生图`、`2` / `改图`、`3` / `出视频`。视频接口暂未开放，会提示到官网使用。
3. **模型**：生图时回复模型索引、别名或「默认」；改图固定使用 15 Qwen Image Edit。
4. **内容**：回复提示词；改图会等待原图公网 URL 或「用上一张」；随时可回复「返回」「取消」。

向导同样支持快捷参数，例如在选模型后的提示词里写 `--cfg 4 --steps 30`。

## 配置项摘要

- **基础**：`base_url`、`api_key`、`proxy_url`（插件独立出站代理，支持热更新）、`proxy_follow_env`（留空时是否跟随环境变量代理）、`default_negative_prompt`、`request_timeout`、`max_concurrency`、`cooldown_seconds`、`allow_group`、`image_count`、`image_retention_hours`、`last_image_ttl`。
- **模型预设**：`use_model_presets`、`width`、`height`、`steps`、`cfg`、`seed`、`z_image_auto_steps`。
- **AI 转换**：`enable_conversion`、`converter_provider`（留空跟随当前会话聊天模型；需填 AstrBot 的聊天提供商 ID，不是梦羽 Key）、`enhancement_level`、`detect_tags`、`convert_timeout`、`convert_retries`、`convert_cache`、`template_*`。
- **绘图策略**：`auto_route`、`anime_model`、`realistic_model`、`auto_aspect`、`auto_quality`、`auto_style`、`auto_negative`。
- **标签与角色**：`tag_validation`、`online_tag_check`、`tag_dedup`、`tag_normalize`、`tag_conflicts`、`max_tags`、`tag_whitelist`、`use_characters`、`custom_characters`、`custom_routes`、`custom_profiles`。
- **对话与交互**：`enable_llm_tool`（总开关）、`enable_llm_edit`、`persona_character`、`confirm_generation`、`enable_memory`、`memory_minutes`、`show_conversion`、`show_prompt`、`show_progress_hint`、`merge_multi_images`、`show_generation_info`。

更改配置后无需重载插件，下一次请求即读取最新值。

## 安装

1. 将 `astrbot_plugin_mengyu_ai` 目录放入 AstrBot 的 `data/plugins/`，或在 WebUI 上传安装包。
2. 安装依赖：

```bash
pip install -r requirements.txt
```

依赖为 `httpx`、`aiohttp`、`Pillow`（后两者用于读取公网原图尺寸；AstrBot 通常已内置）。

3. 在插件配置页填写 `api_key`（可在 `https://sd.exacg.cc/userinfo` 获取），保存即可。

## 关于 Qwen Image Edit 原图 URL

模型 15 通过 `image_source` 接收**可公网访问的原图 URL**：

1. 聊天平台消息中带公网图链的图片或引用图会被自动提取；
2. 可用 `--img https://...` 直接指定，或在等待补发图时直接发送图片链接；
3. 用梦羽生成且返回了公网 URL 的图片，可继续用 `/梦羽微调` 或「用上一张」；
4. 只有本地/内网临时路径的平台会明确提示需要公网图链。

## 测试

```bash
python -m unittest discover -s astrbot_plugin_mengyu_ai/tests
```

覆盖模型预设、自动路由、转换器隔离与缓存、角色/标签校验、绘图记忆、预览确认、单次覆盖和改图 URL 流程。
