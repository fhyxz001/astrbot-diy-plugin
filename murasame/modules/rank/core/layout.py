"""海报版式常量（与服务端 /api/rank-poster 文档保持一致）。

服务端版式：每行 2 张、每 5 行一组（每组 10 张封面），序号跨组连续；
接口参数 ``groups`` 上限 10 组（100 张）。

- 旧版式：封面裁成 288 × 512，单组固定 2560px 高，组间 12px 分隔。
- 新版式：封面按原比例缩放到 288 × 512 以内，行高随封面变化，
  四周与行间各留 16px 空白，整图高度不固定。

插件按「一页 3 组 = 30 张封面」展示，第 N 页取 ``N * 3`` 组后裁出最后 3 组，
因此序号范围是 ``30N-29 ~ 30N``，最多 3 页（90 张）。
"""

from __future__ import annotations

COVERS_PER_GROUP = 10
GROUPS_PER_PAGE = 3
MAX_GROUPS = 10

# 每页封面数 / 最大页码（受服务端 groups 上限约束）
PAGE_SIZE = COVERS_PER_GROUP * GROUPS_PER_PAGE
MAX_PAGE = MAX_GROUPS // GROUPS_PER_PAGE

# 旧版式：单组高度、组间距与整图宽度
GROUP_HEIGHT = 2560
GROUP_GAP = 12
LEGACY_WIDTH = 576

# 新版式：行列数、单格上限、留白与画布底色
COLS = 2
ROWS = COVERS_PER_GROUP // COLS
CELL_W = 288
CELL_H = 512
PAD = 16
CANVAS_WIDTH = COLS * CELL_W + PAD * (COLS + 1)
