#!/usr/bin/env python3
"""彩印（付费彩色丝印）板流水线。

和 `jlc_art.py` 的分工：
  - jlc_art.py      —— 单色/双色（OSP 露铜、沉金）路线：全部用**矢量多边形**表达，
                       因为板子上只有铜/金/丝印三种材料。
  - jlc_colorful.py —— 彩印路线：图案是**一张位图**（EDA 里的「二进制内嵌对象」），
                       贴在顶层/底层丝印层；导出时 `getGerberFile(name, true)`
                       额外产出 FCTS/FCBS/FCBO/FCBM 四件套。

板框：**矩形**（可圆角）。异形剪影是远期规划，不做。
  - 彩印是油墨印刷，矩形板最容易对位、最不容易被工厂微调搞丢彩印数据。
  - 源图的透明区会保留下来 → 该处「不印」→ 露出白色阻焊（将来接沉金开窗就是金色）。

本脚本只处理图像与几何，**不动 EDA**。产物：
  color-top.png   送彩印的位图（8bit 调色板，透明区 = 不印）
  color-bot.png   底面位图（双面时出，已水平镜像）
  write.js        写 EDA 的脚本（位图对象 + 矩形板框 + 挂孔）
  final.png       成品效果图（本机渲染，不走 EDA）
  spec.json       尺寸/像素/字节/颜色数等实测值

坐标约定（实测确认，勿改）：
  EDA 画布 Y 轴向上；`pcb_PrimitiveObject.create` 的 topLeftY 是**图片上边缘**，
  图片向下铺开，占 Y ∈ [topY - heightMm, topY]。
  所以贴满板面时 topLeftY = offset_y + 板高。
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import re
import math
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.path.insert(0, str(Path(__file__).parent))
from jlc_art import (  # noqa: E402  复用已实测的轮廓算法
    MM2MIL,
    _build_edge_loops,
    _chaikin,
    _dp,
    _merge_short,
    derive_figure,
)

# EDA 的 `invoke --code-file` 硬上限 1 MiB（实测 CODE_TOO_LARGE）。
# 位图会以 base64 进脚本，体积 ×1.33，所以 PNG 必须 ≤ ~720 KB，
# 否则写 EDA 那一步直接失败。成品 FCTS 仍会 ≤1 MB（≈1.33×位图）。
MAX_PNG_BYTES = 720_000
DEFAULT_COLORS = 256           # PNG8 上限：UV 打印机自己分色，量化太狠会丢渐变
DEFAULT_PX_PER_MM = 40.0       # ≈1016 dpi，接近 1200dpi 打印机又不过大
MAX_PX_PER_MM = 47.0           # 1200 dpi ≈ 47.24 px/mm
MIN_PX_PER_MM = 18.0
DEFAULT_MARGIN = 0.04          # 主体四周留白（相对主体最长边）
DEFAULT_CORNER_MM = 3.0
HOLE_DIAMETER_MM = 2.0
HOLE_EDGE_MM = 5.0             # 挂孔中心距板顶边

# 沉金高光（参考件实测口径，见 docs/evidence/彩印导出实测.md）
#   小樱-雨牌 顶开窗 11.8% / 401 区；银狼彩 13.3% / 51 区；风瑾彩 10.4% / 126 区
DEFAULT_GOLD_PCT = 12.0        # 目标沉金面积占板面比例
GOLD_MIN_AREA_MM2 = 0.30       # 小于这个面积的沉金块会被丢掉（工厂微调容差 0.2mm）
GOLD_MIN_WIDTH_MM = 0.40       # 沉金块最小宽度，窄于此容易被套准吃掉
COPPER_SMOOTH_MM = 0.10
GOLD_OVERLAP_MM = 0.12         # 开窗比挖空大 0.12mm：让油墨压住金边，避免对位白缝
INNER_FRAME_MARGIN_MM = 0.60   # 内嵌金框离板边距离（包边沉金做不了）
INNER_FRAME_WIDTH_MM = 1.20    # 金框环宽

# ── 卡片化 ────────────────────────────────────────────────────────────
# 彩印板只有四种材料状态：①油墨 ②白阻焊（透明区） ③沉金 ④镂空。
# 「背景板」= 在透明区先铺一层深色油墨（白底/浅色主体不再糊成一片）；
# 「金线」= 沿剪影或卡片边压一条 0.4mm 金色描边（贴纸感/卡册感的主要来源）。
BACKPLATE_DEFAULT_INSET_MM = 1.6
BACKPLATE_DEFAULT_RADIUS_MM = 4.0
KEYLINE_WIDTH_MM = 0.40
KEYLINE_MIN_PERIMETER_MM = 2.0
KEYLINE_SIMPLIFY_MM = 0.10


def log(msg: str) -> None:
    print(msg, flush=True)


# ─── 彩印搭配的工艺方案（preset）────────────────────────────────────
# 一块彩印板上只有四种"材料状态"：
#   ① 油墨色（彩印）  ② 白色阻焊（不印、不开窗 → 白底留白，免费）
#   ③ 沉金（开窗 + 铺铜）  ④ 镂空/孔（挖穿）
# 下面每个 preset 决定「谁负责表现什么」，是给 AI 与用户沟通的共同词汇。
CRAFT_PRESETS = {
    "clean": {
        "name": "纯彩印",
        "desc": "图案 100% 由油墨表现，不沉金、不镂空。最省事、最不容易出问题。",
        "goldPct": 0.0,
        "goldStrategy": "none",
        "copperPour": "full",
        "bestFor": "颜色已经很满的插画、渐变多的图",
        "risk": "板面只有油墨一层质感，摸起来是平的",
    },
    "goldAccent": {
        "name": "金色配饰",
        "desc": "只给「看起来是金属/金色」的部位沉金：宝石镶边、发饰、纽扣、"
                "武器金属件、徽章。位图里这些地方挖透明，成品是真金色反光。",
        "goldPct": 6.0,
        "goldStrategy": "accents",
        "copperPour": "full",
        "bestFor": "有明确金/银配饰的二次元立绘（最常见）",
        "risk": "配饰太小的图会挑不到东西，自动退化成高光策略",
    },
    "goldHighlight": {
        "name": "高光沉金",
        "desc": "按「比周围亮」挑高光块沉金：眼睛高光、金属边、亮部色块。"
                "不依赖色相，适合没有明显金色配饰的图。",
        "goldPct": 8.0,
        "goldStrategy": "highlights",
        "copperPour": "full",
        "bestFor": "银色/冷色系角色、金属质感强的图",
        "risk": "亮背景大的图容易把背景吃掉（已用局部对比压制，仍需看图确认）",
    },
    "goldInnerFrame": {
        "name": "内嵌金框",
        "desc": "离板边 0.6mm 往内画一圈沉金框（环宽 1.2mm），中间全彩。卡片感最强。"
                "**不是包边**：板框最外一圈做不了沉金（工厂先切割再镀铜，会留空隙）。",
        "goldPct": 0.0,
        "goldStrategy": "innerFrame",
        "copperPour": "full",
        "bestFor": "收藏卡、通行证、有外框设计的图",
        "risk": "环宽固定，窄长板会显得框很粗；离板边不足会触发挥边风险",
    },
    "goldOutline": {
        "name": "金色描边",
        "desc": "沿主体剪影压一条 0.4mm 金色描边（位图挖透明 + 铜线 + 开窗），"
                "像贴纸/徽章的金属包边。不需要图中本来有金色。",
        "goldPct": 0.0,
        "goldStrategy": "none",
        "keyline": "silhouette",
        "keylineWidthMm": 0.40,
        "copperPour": "full",
        "bestFor": "剪影清晰的立绘、透明底素材、纪念牌",
        "risk": "轮廓细碎（发丝、飘带）会被简化，太小的分叉不描",
    },
    "card": {
        "name": "深色卡片",
        "desc": "整板先铺一层深色油墨当「卡纸」，浅色主体压在上面不再和白底融成一片；"
                "离板边 1.6mm 处再压一圈金色框，最外留白边。卡册/收藏卡观感。",
        "goldPct": 0.0,
        "goldStrategy": "none",
        "backplate": "auto",
        "backplateInsetMm": 1.6,
        "backplateRadiusMm": 4.0,
        "keyline": "frame",
        "keylineWidthMm": 0.40,
        "copperPour": "full",
        "bestFor": "白/浅色主体、透明底立绘、想要收藏卡质感的图",
        "risk": "深色底会吃掉插画自带的暗部；白边只有 1.6mm，裁切偏移会更明显",
    },
}
DEFAULT_CRAFT = "card"


# ── 卡片化的几何辅助 ───────────────────────────────────────────────

def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    s = value.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        raise SystemExit(f"背景板颜色格式不对：{value}（要 #RRGGBB）")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def auto_backplate_color(rgb: np.ndarray, alpha: np.ndarray) -> tuple[int, int, int]:
    """从画面暗部取一个「同色相、压暗」的底色，避免固定黑底与插画撞色。"""
    vis = rgb[alpha > 127]
    if vis.size == 0:
        return (20, 22, 28)
    luma = vis.astype(np.float32) @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    dark = vis[luma <= np.percentile(luma, 25)]
    if dark.size == 0:
        dark = vis
    med = np.median(dark.astype(np.float32), axis=0)
    mx = float(med.max()) or 1.0
    scaled = med * (46.0 / mx)          # 压到很暗，只保留色相
    return tuple(int(max(8, min(255, round(c)))) for c in scaled)


def rounded_rect_mask(w_px: int, h_px: int, inset_mm: float, radius_mm: float,
                      px_per_mm: float) -> np.ndarray:
    """板内缩一圈的圆角矩形掩膜（像素坐标，左上原点）。"""
    img = Image.new("L", (w_px, h_px), 0)
    d = ImageDraw.Draw(img)
    x0, y0 = inset_mm * px_per_mm, inset_mm * px_per_mm
    x1, y1 = w_px - 1 - inset_mm * px_per_mm, h_px - 1 - inset_mm * px_per_mm
    if x1 - x0 < 2 or y1 - y0 < 2:
        return np.asarray(img) > 127
    r = max(0.0, min(radius_mm * px_per_mm, (x1 - x0) / 2 - 0.5, (y1 - y0) / 2 - 0.5))
    if r <= 1.0:
        d.rectangle([x0, y0, x1, y1], fill=255)
    else:
        d.rounded_rectangle([x0, y0, x1, y1], radius=r, fill=255)
    return np.asarray(img) > 127


def ribbon_quads(points_mm: list, width_mm: float, closed: bool = True) -> list:
    """折线 → 一串填充四边形（每段一个 + 每个拐点一个小方块）。

    为什么不用「环形多边形」：EDA 的单多边形填充没有孔洞概念，
    环的内孔会被一起填满 → 环带变成实心圆盘（实测踩过）。
    拆成四边的办法只适合矩形框；沿剪影的环形只能这样切成小块。
    """
    pts = [tuple(p) for p in points_mm]
    if len(pts) < 2:
        return []
    if closed and pts[0] != pts[-1]:
        pts.append(pts[0])
    hw = width_mm / 2.0
    quads: list = []
    for i in range(len(pts) - 1):
        (x0, y0), (x1, y1) = pts[i], pts[i + 1]
        dx, dy = x1 - x0, y1 - y0
        seg = math.hypot(dx, dy)
        if seg < 1e-6:
            continue
        nx, ny = -dy / seg * hw, dx / seg * hw
        quads.append([(x0 + nx, y0 + ny), (x1 + nx, y1 + ny),
                      (x1 - nx, y1 - ny), (x0 - nx, y0 - ny)])
    patch = pts[:-1] if closed else pts
    for (x, y) in patch:
        quads.append([(x - hw, y - hw), (x + hw, y - hw),
                      (x + hw, y + hw), (x - hw, y + hw)])
    return [[[round(q[0], 3), round(q[1], 3)] for q in quad] for quad in quads]

# ══════════════════════════════════════════════════════════════════════
# 图像准备
# ══════════════════════════════════════════════════════════════════════

def load_source(src: Path) -> tuple[np.ndarray, np.ndarray | None]:
    im = Image.open(src)
    im.load()
    if im.mode in ("RGBA", "LA"):
        arr = np.asarray(im.convert("RGBA"))
        alpha = arr[:, :, 3]
        if int(alpha.min()) > 250:      # 全不透明就当没有 alpha
            alpha = None
        return arr[:, :, :3].copy(), (None if alpha is None else alpha.copy())
    return np.asarray(im.convert("RGB")).copy(), None


def subject_box(rgb: np.ndarray, alpha: np.ndarray | None, margin: float):
    """主体包围盒 + 留白（留白按主体最长边的比例）。"""
    figure, method = derive_figure(rgb, alpha)
    ys, xs = np.where(figure)
    if len(ys) == 0:
        raise SystemExit("源图里找不到主体（全透明或全背景）。")
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    w, h = x1 - x0, y1 - y0
    pad = int(round(max(w, h) * max(0.0, margin)))
    H, W = figure.shape
    return (max(0, x0 - pad), max(0, y0 - pad), min(W, x1 + pad), min(H, y1 + pad)), method


def _loop_signed_area(loop: list) -> float:
    """鞋带公式（像素坐标，y 向下）。外轮廓与内孔的方向相反，用来区分两者。"""
    s = 0.0
    n = len(loop)
    for i in range(n):
        x1, y1 = loop[i]
        x2, y2 = loop[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return s / 2.0


def outer_loops(mask: np.ndarray, min_area_ratio: float = 0.01,
                max_loops: int = 4) -> list:
    """只要外轮廓，丢掉内孔（白底图里「白头发被洪水填充吃掉」会产生上百个内孔）。

    判据：取面积最大的那个轮廓的方向为正，同方向的才是外轮廓；
    再按面积过滤掉 < 最大面积 × min_area_ratio 的碎轮廓。
    """
    loops = [lp for lp in _build_edge_loops(mask) if len(lp) >= 4]
    if not loops:
        return []
    areas = [abs(_loop_signed_area(lp)) for lp in loops]
    main = max(range(len(loops)), key=lambda i: areas[i])
    sign = 1.0 if _loop_signed_area(loops[main]) > 0 else -1.0
    keep = []
    for lp, ar in zip(loops, areas):
        if ar < areas[main] * min_area_ratio:
            continue
        if (_loop_signed_area(lp) > 0) != (sign > 0):
            continue
        keep.append(lp)
    keep.sort(key=lambda lp: -abs(_loop_signed_area(lp)))
    return keep[:max_loops]


def _polyline_length(points_mm: list, closed: bool = False) -> float:
    if len(points_mm) < 2:
        return 0.0
    pts = list(points_mm) + ([points_mm[0]] if closed else [])
    total = 0.0
    for i in range(len(pts) - 1):
        dx = pts[i + 1][0] - pts[i][0]
        dy = pts[i + 1][1] - pts[i][1]
        total += math.hypot(dx, dy)
    return total


def _largest_loop(mask: np.ndarray) -> list | None:
    loops = [lp for lp in _build_edge_loops(mask) if len(lp) >= 4]
    if not loops:
        return None
    return max(loops, key=lambda lp: _polyline_length(lp, closed=True))


def prepare_art(rgb, alpha, box, width_mm, colors, px_per_mm, dither,
                gold_pct: float = 0.0, gold_strategy: str = "highlights",
                gold_mask_path: Path | None = None,
                gold_region_ids: list[int] | None = None,
                backplate: str | None = None,
                backplate_inset_mm: float = BACKPLATE_DEFAULT_INSET_MM,
                backplate_radius_mm: float = BACKPLATE_DEFAULT_RADIUS_MM,
                keyline: str | None = None,
                keyline_width_mm: float = KEYLINE_WIDTH_MM):
    """裁到主体 → 缩放到板尺寸 → 铺卡片底 → 挖金区 → 描金线 → 量化 → PNG。

    三个「谁表现什么」的开关，可以单独开、也可以叠加：
      * `gold_pct` / `gold_strategy`：块状沉金（配饰 / 高光），位图挖透明 + 多边形；
      * `backplate`：卡片底色油墨（透明区不再直接露白阻焊）；
      * `keyline`：沿主体剪影或卡片边压金色描边（ribbon 四边形，不产生环孔）。
    挖透明与几何来自同一份像素掩膜 / 同一组折线，所以天然对位。
    """
    x0, y0, x1, y1 = box
    crop_rgb = Image.fromarray(rgb[y0:y1, x0:x1], "RGB")
    src_w, src_h = crop_rgb.size
    height_mm = width_mm * src_h / src_w

    # 透明区：源图 alpha；没有 alpha 就全不透明（白底图直接印白）
    if alpha is None:
        crop_alpha = Image.new("L", (src_w, src_h), 255)
    else:
        crop_alpha = Image.fromarray(alpha[y0:y1, x0:x1], "L")

    # EDA invoke 有 1 MiB 代码上限，位图 base64 会占掉 1.33 倍体积，
    # 所以目标 PNG 必须 ≤ 约 750 KB。这里先按像素数预估，超了自动降密度。
    target_w = max(32, int(round(width_mm * px_per_mm)))
    target_h = max(32, int(round(target_w * src_h / src_w)))
    if target_w > src_w:                      # 放大不增加细节，只增大文件
        target_w, target_h = src_w, max(1, int(round(src_w * src_h / src_w)))

    art = crop_rgb.resize((target_w, target_h), Image.LANCZOS)
    am = crop_alpha.resize((target_w, target_h), Image.LANCZOS).point(lambda v: 255 if v > 127 else 0)

    ppm = target_w / width_mm
    n = max(2, min(64, colors))
    rgb_np = np.asarray(art.convert("RGB")).copy()
    a = np.asarray(am).copy()
    figure_mask = (a > 127).copy()
    fig = a > 127

    # ① 卡片底：透明区先铺一层深色油墨（浅色主体不再和白底融为一体）
    backplate_info = None
    if backplate and str(backplate).strip().lower() not in ("", "none", "off"):
        if str(backplate).strip().lower() == "auto":
            color = auto_backplate_color(rgb_np, a)
        else:
            color = _hex_to_rgb(str(backplate))
        shape = rounded_rect_mask(target_w, target_h, backplate_inset_mm,
                                  backplate_radius_mm, ppm)
        base = np.array(color, dtype=np.uint8)
        rgb_np = np.where(fig[..., None], rgb_np, base)
        a = np.where(shape, 255, 0).astype(np.uint8)
        fig = a > 127
        backplate_info = {
            "color": "#%02x%02x%02x" % color,
            "insetMm": round(backplate_inset_mm, 2),
            "radiusMm": round(backplate_radius_mm, 2),
        }

    # ② 块状沉金
    gold_mask = None
    _polys: list = []
    gold_stats = {"goldPct": 0.0, "regions": 0}
    if gold_region_ids:
        # 按「候选区域编号」选：AI/用户指认过的那几块
        lab, regs = gold_candidates(rgb_np, fig, ppm)
        gold_mask = mask_from_region_ids(lab, regs, gold_region_ids)
        picked = [r for r in regs if r["id"] in set(gold_region_ids)]
        gold_stats = {
            "goldPct": round(float(gold_mask.sum()) / max(1, int(fig.sum())) * 100, 2),
            "regions": len(picked),
            "source": "region-ids",
            "pickedIds": gold_region_ids,
            "picked": picked,
        }
        _polys = gold_polygons(gold_mask, ppm)
        a = knock_out(a, gold_mask)
    elif gold_mask_path is not None:
        # 外部蒙版优先：不再猜位置，只做「挖透明 + 出多边形」
        ext = load_external_gold_mask(gold_mask_path, (target_w, target_h))
        gold_mask = ext & fig
        area_mm2 = float(gold_mask.sum()) / (ppm ** 2)
        gold_stats = {
            "goldPct": round(area_mm2 / (width_mm * height_mm) * 100, 2),
            "regions": len(_build_edge_loops(gold_mask)),
            "source": "external-mask",
        }
        gold_mask = _filter_blobs(gold_mask, ppm, GOLD_MIN_AREA_MM2, 80)
        _polys = gold_polygons(gold_mask, ppm)
        a = knock_out(a, gold_mask)
    elif gold_strategy == "innerFrame":
        # 内嵌金框：四条独立矩形，**必须**从位图里挖掉同样的四条，否则油墨会盖住金。
        # 早期用一个「沿主体距离变换的环带」做掩膜，结果环带多边形的内孔被填充，
        # 整块主体被挖成透明 → 预览变成一张白椭圆（实测踩过）。
        bars_mm = _frame_polys(width_mm, height_mm)
        bar_img = Image.new("L", (target_w, target_h), 0)
        bd = ImageDraw.Draw(bar_img)
        for bar in bars_mm:
            bd.polygon([(x * ppm, target_h - y * ppm) for x, y in bar], fill=255)
        gold_mask = np.asarray(bar_img) > 127
        a = knock_out(a, gold_mask)
        area_mm2 = float(gold_mask.sum()) / (ppm ** 2)
        gold_stats = {
            "goldPct": round(area_mm2 / (width_mm * height_mm) * 100, 2),
            "regions": len(bars_mm),
            "source": "inner-frame",
        }
    elif gold_pct > 0:
        gold_mask, gold_stats = pick_gold_from_figure(rgb_np, fig, ppm, gold_pct,
                                                      gold_strategy)
        gold_mask = _reconcile_mask(gold_mask, px_per_mm=ppm)
        _polys = gold_polygons(gold_mask, ppm)
        a = knock_out(a, gold_mask)

    # ③ 金色描边：沿主体剪影 / 沿卡片边（ribbon 四边形，不会把环孔填实）
    gold_strokes: list = []
    keyline_kind = (keyline or "").strip().lower()
    if keyline_kind not in ("", "none", "off"):
        kwidth = max(0.20, float(keyline_width_mm))
        band_px = max(1, int(round(kwidth * ppm)))
        if keyline_kind == "silhouette" and alpha is None:
            # 不透明图没有可分离背景：剪影掩膜≈整幅画，描边只会贴着板边（等于没有），
            # 还容易被白底洪水填充搞得满画面乱爬。改成内缩金框，观感更稳。
            log("  ! 源图没有透明底，剪影描边改为内缩金框（要真描边请先抠图）")
            keyline_kind = "frame"
        loops_mm: list = []
        loops_px: list = []
        if keyline_kind in ("frame", "both"):
            # 卡片边是已知几何，直接用 mm 圆角矩形，别从像素轮廓里描（会出上万个小四边形）
            r = max(0.0, min(backplate_radius_mm,
                             (width_mm - 2 * backplate_inset_mm) / 2 - 0.01,
                             (height_mm - 2 * backplate_inset_mm) / 2 - 0.01))
            frame_mm = rounded_rect_points(backplate_inset_mm, backplate_inset_mm,
                                           width_mm - 2 * backplate_inset_mm,
                                           height_mm - 2 * backplate_inset_mm, r)
            if _polyline_length(frame_mm, closed=True) >= KEYLINE_MIN_PERIMETER_MM:
                loops_mm.append(frame_mm)
                loops_px.append([(x * ppm, target_h - y * ppm) for x, y in frame_mm])
        if keyline_kind in ("silhouette", "both"):
            # 剪影：透明底用 alpha；白底图用 derive_figure 的「白底洪水填充」，
            # 否则主体掩膜 = 整张画 → 描边贴着板边，等于没有。
            src_rgb_np = np.asarray(art.convert("RGB"))
            src_alpha_np = np.asarray(am)
            sil, _ = derive_figure(src_rgb_np, src_alpha_np if alpha is not None else None)
            for lp in outer_loops(sil):
                if len(lp) < 4:
                    continue
                sp = _dp(lp, max(1.0, KEYLINE_SIMPLIFY_MM * ppm))
                if len(sp) < 4:
                    continue
                mm = [[round(x / ppm, 3), round((target_h - y) / ppm, 3)] for x, y in sp]
                if _polyline_length(mm, closed=True) < KEYLINE_MIN_PERIMETER_MM:
                    continue
                loops_mm.append(mm)
                loops_px.append(sp)
        if loops_mm:
            band = Image.new("L", (target_w, target_h), 0)
            bd = ImageDraw.Draw(band)
            for lp in loops_px:
                bd.line([(float(x), float(y)) for x, y in lp], fill=255,
                        width=band_px, joint="curve")
            a = knock_out(a, np.asarray(band) > 127)
            for lp in loops_mm:
                gold_strokes.append({
                    "points": lp,
                    "closed": True,
                    "inkWidthMm": round(kwidth, 3),
                    # 开窗比挖空大 2×overlap：油墨压住金边，避免对位白缝
                    "widthMm": round(kwidth + 2 * GOLD_OVERLAP_MM, 3),
                })
            line_area = sum(_polyline_length(lp, closed=True) for lp in loops_mm) * kwidth
            gold_stats = dict(gold_stats)
            gold_stats["keylinePct"] = round(line_area / (width_mm * height_mm) * 100, 2)
            gold_stats["keylineCount"] = len(loops_mm)

    # ④ 量化 + 透明索引
    use_transparency = bool(np.any(a == 0))
    idx, pal = _requantize_ignoring_transparent(rgb_np, a, n, dither)
    info = {}
    if use_transparency:
        trans_idx = len(pal) // 3
        idx[a == 0] = trans_idx
        pal = pal + [0, 0, 0]
        info = {"transparency": trans_idx}

    out = Image.fromarray(idx, "P")
    out.putpalette(pal)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True, **info)

    return {
        "pngBytes": buf.getvalue(),
        "wPx": target_w,
        "hPx": target_h,
        "widthMm": round(width_mm, 3),
        "heightMm": round(height_mm, 3),
        "pxPerMm": round(target_w / width_mm, 3),
        "colors": n,
        "transparent": use_transparency,
        "goldMask": gold_mask,
        "goldPolys": _polys,
        "goldStrokes": gold_strokes,
        "goldStats": gold_stats,
        "backplate": backplate_info,
        "figureMask": figure_mask,
    }


def fit_budget(rgb, alpha, box, width_mm, colors, px_per_mm, dither, gold_pct=0.0,
               gold_strategy: str = "highlights", gold_mask_path: Path | None = None,
               gold_region_ids: list[int] | None = None,
               backplate: str | None = None,
               backplate_inset_mm: float = BACKPLATE_DEFAULT_INSET_MM,
               backplate_radius_mm: float = BACKPLATE_DEFAULT_RADIUS_MM,
               keyline: str | None = None,
               keyline_width_mm: float = KEYLINE_WIDTH_MM):
    """压到 MAX_PNG_BYTES 以内：先降色阶，再降像素密度。

    默认 256 色（PNG8 上限）—— UV 打印机自己是 6 色分色，我们再狠压只会丢渐变。
    只有体积超限时才逐级降：256 → 192 → 128 → 96 → 64 → 48 → 32。
    """
    levels = [c for c in (colors, 192, 128, 96, 64, 48, 32) if c <= colors]
    tries = [(c, px_per_mm) for c in levels]
    for p in (px_per_mm * 0.85, px_per_mm * 0.7, px_per_mm * 0.55):
        if p < MIN_PX_PER_MM:
            continue
        tries += [(c, p) for c in (128, 96, 64, 48, 32)]
    seen, best = set(), None
    for c, p in tries:
        key = (c, round(p, 1))
        if key in seen:
            continue
        seen.add(key)
        art = prepare_art(rgb, alpha, box, width_mm, c, p, dither, gold_pct,
                          gold_strategy, gold_mask_path, gold_region_ids,
                          backplate, backplate_inset_mm, backplate_radius_mm,
                          keyline, keyline_width_mm)
        if best is None or len(art["pngBytes"]) < len(best["pngBytes"]):
            best = art
        if len(art["pngBytes"]) <= MAX_PNG_BYTES:
            return art
    return best


# ══════════════════════════════════════════════════════════════════════
# 几何：矩形（可圆角）板框
# ══════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════
# 沉金高光：从位图里挑「高光/边缘/装饰件」→ 位图挖透明 + 开窗多边形
# ══════════════════════════════════════════════════════════════════════

def _luma(rgb: np.ndarray) -> np.ndarray:
    return (0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2])


def _gradient_mag(gray: np.ndarray) -> np.ndarray:
    """Sobel 梯度幅值（无 scipy 依赖）。"""
    g = gray.astype(np.float32)
    kx = np.array([[-1, 0, 1], [-2, 0, 2], [-1, 0, 1]], dtype=np.float32)
    ky = kx.T
    gx = np.zeros_like(g)
    gy = np.zeros_like(g)
    gx[1:-1, 1:-1] = (g[1:-1, 2:] - g[1:-1, :-2]) * 2 + (g[:-2, 2:] - g[:-2, :-2]) + (g[2:, 2:] - g[2:, :-2])
    gy[1:-1, 1:-1] = (g[2:, 1:-1] - g[:-2, 1:-1]) * 2 + (g[2:, :-2] - g[:-2, :-2]) + (g[2:, 2:] - g[:-2, 2:])
    return np.hypot(gx, gy)


def _morph(mask: np.ndarray, r: int, grow: bool) -> np.ndarray:
    if r <= 0:
        return mask.copy()
    out = mask.copy()
    for _ in range(r):
        if grow:
            p = np.pad(out, 1, constant_values=False)
            out = (p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:] | p[1:-1, 1:-1])
        else:
            p = np.pad(out, 1, constant_values=False)
            out = (p[:-2, 1:-1] & p[2:, 1:-1] & p[1:-1, :-2] & p[1:-1, 2:] & p[1:-1, 1:-1])
    return out


def _rgb_to_hsv(rgb: np.ndarray):
    """向量化 RGB→HSV（H 0..360, S/V 0..1），避免依赖 skimage。"""
    a = rgb.astype(np.float32) / 255.0
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    mx = a.max(axis=2)
    mn = a.min(axis=2)
    diff = mx - mn
    h = np.zeros_like(mx)
    mask = diff > 1e-6
    # 分区计算
    idx = mask & (mx == r)
    h[idx] = ((g[idx] - b[idx]) / diff[idx]) % 6
    idx = mask & (mx == g)
    h[idx] = ((b[idx] - r[idx]) / diff[idx]) + 2
    idx = mask & (mx == b)
    h[idx] = ((r[idx] - g[idx]) / diff[idx]) + 4
    h = h * 60.0
    sat = np.where(mx > 1e-6, diff / np.maximum(mx, 1e-6), 0.0)
    return h, sat, mx


def warm_candidates(rgb: np.ndarray, figure: np.ndarray) -> np.ndarray:
    """挑「看起来像金属/金色配饰」的像素：暖色相 + 足够亮。

    覆盖两类常见配饰：
      - 金色/黄铜：H 35–62°、S ≥ 0.45、V ≥ 0.45
      - 银色/白金属：S < 0.15（近中性）且 V ≥ 0.80
    这两类正是二次元图里宝石镶边、发饰、纽扣、武器金属件的典型颜色。
    """
    h, sat, v = _rgb_to_hsv(rgb)
    # 真金色/黄铜：H 35–62°、饱和度高、不太暗。
    # 实测收紧前 H18–68 + S0.22 会把粉色头发（H≈345）和肤色（H≈15–28, S≈0.2）
    # 大片吞进来，沉金散成一片黄斑 —— 所以饱和度门槛必须高。
    # 金属色判定：暖黄铜/金 —— 色相 35–58°、饱和度高、明度中高
    gold = (h >= 35) & (h <= 58) & (sat >= 0.50) & (v >= 0.40) & (v <= 0.95)
    # 银白金属：近中性（饱和极低）+ 很亮，但排除纯白大面积（白袖子/白衣服）
    silver = (sat < 0.10) & (v >= 0.82)
    cand = (gold | silver) & figure
    # 银白候选如果连成大片（>3% 画面），多半是白色衣物，整类丢掉
    if silver.sum() > figure.size * 0.03:
        cand = gold & figure
    return cand


def _distance_to_edge(mask: np.ndarray, max_iter: int = 200) -> np.ndarray:
    """到最近背景像素的距离（像素，整数近似）。

    做法：反复腐蚀，每轮 +1。腐蚀到全空为止（上限 max_iter）。
    比 scipy.ndimage.distance_transform_edt 慢一些，但只在小图上用，且无额外依赖。
    """
    dist = np.zeros(mask.shape, dtype=np.int32)
    cur = mask.copy()
    for i in range(1, max_iter + 1):
        cur = _morph(cur, 1, False)
        if not cur.any():
            break
        dist[cur] = i
    # 边缘那一圈距离 1，内部更远
    dist[mask & (dist == 0)] = 1
    return dist


def label_components(mask: np.ndarray) -> tuple[np.ndarray, list[dict]]:
    """连通域标记（4 邻接 BFS），返回 (labels, regions)。

    纯 numpy，无 scipy。区域数量通常几十个，BFS 足够快。
    """
    h, w = mask.shape
    labels = np.zeros((h, w), dtype=np.int32)
    regions: list[dict] = []
    ys, xs = np.where(mask)
    if len(ys) == 0:
        return labels, regions

    cur = 0
    seen = np.zeros((h, w), dtype=bool)
    for y0, x0 in zip(ys.tolist(), xs.tolist()):
        if seen[y0, x0]:
            continue
        cur += 1
        stack = [(y0, x0)]
        seen[y0, x0] = True
        pts = []
        while stack:
            y, x = stack.pop()
            pts.append((y, x))
            labels[y, x] = cur
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                ny, nx = y + dy, x + dx
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    stack.append((ny, nx))
        pys = [q[0] for q in pts]
        pxs = [q[1] for q in pts]
        regions.append({
            "label": cur,
            "pixels": len(pts),
            "bbox": [min(pxs), min(pys), max(pxs), max(pys)],
            "centroid": [sum(pxs) / len(pts), sum(pys) / len(pts)],
        })
    return labels, regions


def gold_candidates(rgb: np.ndarray, figure: np.ndarray, px_per_mm: float,
                    min_area_mm2: float = 0.8, max_area_mm2: float = 400.0,
                    palette: int = 16, limit: int = 60) -> tuple[np.ndarray, list[dict]]:
    """把图切成「像色块的区域」，每个区域量出客观特征，交给 AI/用户指认。

    **为什么不用色相硬筛**：实测过 —— 有的图金色是高饱和黄铜（H≈45°），
    有的图金色是低饱和米金（H≈35° 但 S≈0.1），还有的根本是银白。
    用固定色相窗口筛，前一种能中、后两种全漏；反过来放宽窗口，
    粉色头发和肤色又会被整片吞进来。**所以算法不做「是不是金」这个判断。**

    这里只做「分割 + 测量」：
      ① 颜色量化成 palette 色（去噪，把渐变拍平成色块）
      ② 每种颜色取连通域
      ③ 过滤掉过大（背景/衣服）和过小（噪点）的块
      ④ 量面积 / 位置 / 色相 / 饱和 / 明度 / 紧凑度 / 局部对比
    AI 拿到标注图 + 这张表，指认「第几号是宝石/发饰/纽扣」；
    pipeline 用 --gold-regions 精确执行。
    """
    h, w = rgb.shape[:2]
    q = Image.fromarray(rgb, "RGB").quantize(colors=max(4, palette),
                                             method=Image.Quantize.MEDIANCUT)
    idx = np.asarray(q, dtype=np.uint8)
    pal = q.getpalette() or []

    lum = _luma(rgb)
    h_arr, s_arr, v_arr = _rgb_to_hsv(rgb)
    big = Image.fromarray(np.clip(lum, 0, 255).astype(np.uint8), "L").filter(
        ImageFilter.GaussianBlur(radius=max(6.0, 2.0 * px_per_mm)))
    local = lum.astype(np.float32) - np.asarray(big, dtype=np.float32)

    flat_labels = np.zeros((h, w), dtype=np.int32)
    regions: list[dict] = []
    next_id = 0
    for ci in range(int(idx.max()) + 1):
        mask = (idx == ci) & figure
        if not mask.any():
            continue
        lab, regs = label_components(mask)
        for r in regs:
            area_mm2 = r["pixels"] / (px_per_mm ** 2)
            if area_mm2 < min_area_mm2 or area_mm2 > max_area_mm2:
                continue
            next_id += 1
            flat_labels[lab == r["label"]] = next_id
            m = lab == r["label"]
            x0, y0, x1, y1 = r["bbox"]
            bw = (x1 - x0 + 1)
            bh = (y1 - y0 + 1)
            pr, pg, pb = pal[ci * 3: ci * 3 + 3]
            regions.append({
                "id": next_id,
                "label": next_id,
                "areaMm2": round(area_mm2, 2),
                "bboxMm": [round(x0 / px_per_mm, 2), round(y0 / px_per_mm, 2),
                           round(bw / px_per_mm, 2), round(bh / px_per_mm, 2)],
                "centroidPct": [round(r["centroid"][0] / w * 100, 1),
                                round(r["centroid"][1] / h * 100, 1)],
                "rgb": [int(pr), int(pg), int(pb)],
                "hueDeg": round(float(h_arr[m].mean()), 1),
                "sat": round(float(s_arr[m].mean()), 3),
                "val": round(float(v_arr[m].mean()), 3),
                "localContrast": round(float(local[m].mean()), 1),
                "fillRatio": round(float(r["pixels"] / max(1, bw * bh)), 3),
                "aspect": round(bw / max(1, bh), 2),
                "pixels": r["pixels"],
            })

    # 排序：先按「像配饰的程度」——面积 2–80mm²、紧凑、比周围亮
    def prio(r):
        a = r["areaMm2"]
        size_score = 1.0 if 2 <= a <= 80 else (0.6 if a <= 200 else 0.2)
        return -(size_score * 0.5 + r["fillRatio"] * 0.3
                 + max(0.0, min(1.0, r["localContrast"] / 25.0)) * 0.2)

    regions.sort(key=prio)
    regions = regions[:limit]
    for i, r in enumerate(regions, 1):
        r["id"] = i
    return flat_labels, regions


def mask_from_region_ids(labels: np.ndarray, regions: list[dict],
                         ids: list[int]) -> np.ndarray:
    """把选中的区域 id 合成一张布尔掩膜。"""
    want = {r["label"] for r in regions if r["id"] in set(ids)}
    if not want:
        return np.zeros(labels.shape, dtype=bool)
    sel = np.zeros(labels.shape, dtype=bool)
    for lab in want:
        sel |= labels == lab
    return sel


def draw_candidates(rgb: np.ndarray, labels: np.ndarray, regions: list[dict],
                    path: Path, px_per_mm: float, max_label: int = 40) -> None:
    """画编号标注图：AI 看图 + 读编号表 → 指认「第几号该沉金」。

    标注规则（为了让人/模型一眼看清）：
      - 每个候选区域画红框
      - 框左上角写编号（黑底黄字，字号随图大小自适应）
      - 只标最大的 max_label 个，避免糊满整图
    """
    im = Image.fromarray(rgb).convert("RGB")
    d = ImageDraw.Draw(im)
    fs = max(14, int(min(im.size) / 40))
    try:
        from PIL import ImageFont
        font = ImageFont.truetype("arial.ttf", fs)
    except Exception:
        font = None

    for reg in regions[:max_label]:
        bx, by, bw, bh = reg["bboxMm"]
        x0 = bx * px_per_mm
        y0 = by * px_per_mm
        x1 = (bx + bw) * px_per_mm
        y1 = (by + bh) * px_per_mm
        d.rectangle([x0, y0, x1, y1], outline=(255, 40, 40), width=max(2, fs // 8))
        tag = str(reg["id"])
        tw = (fs * 0.62) * len(tag) + 6
        ty = max(0, y0 - fs - 4)
        d.rectangle([x0, ty, x0 + tw, ty + fs + 4], fill=(0, 0, 0))
        d.text((x0 + 3, ty + 2), tag, fill=(255, 230, 0), font=font)
    im.save(path)


def _filter_blobs(mask: np.ndarray, px_per_mm: float, min_area_mm2: float,
                  max_blocks: int = 80) -> np.ndarray:
    """按块面积过滤：最小面积 + 块数上限（超了就抬门槛，保留最大的那些）。"""
    cur = min_area_mm2
    for _ in range(8):
        loops = _build_edge_loops(mask)
        sizes = []
        for lp in loops:
            if len(lp) < 4:
                continue
            a = 0.0
            for i in range(len(lp)):
                x1, y1 = lp[i]
                x2, y2 = lp[(i + 1) % len(lp)]
                a += x1 * y2 - x2 * y1
            sizes.append((abs(a) / 2 / (px_per_mm ** 2), lp))
        if not sizes:
            return np.zeros(mask.shape, dtype=bool)
        sizes.sort(key=lambda t: -t[0])
        keep = [t for t in sizes if t[0] >= cur][:max_blocks]
        if keep:
            img = Image.new("L", (mask.shape[1], mask.shape[0]), 0)
            d = ImageDraw.Draw(img)
            for _, lp in keep:
                d.polygon([(float(x), float(y)) for (x, y) in lp], fill=255)
            out = mask & (np.asarray(img) > 127)
            if out.any():
                return out
        cur *= 2.0
    return np.zeros(mask.shape, dtype=bool)


def pick_gold_regions(rgb: np.ndarray, alpha: np.ndarray | None, px_per_mm: float,
                      gold_pct: float) -> tuple[np.ndarray, dict]:
    figure, _ = derive_figure(rgb, alpha)
    return pick_gold_from_figure(rgb, figure, px_per_mm, gold_pct)


def pick_gold_from_figure(rgb: np.ndarray, figure: np.ndarray, px_per_mm: float,
                          gold_pct: float, strategy: str = "highlights") -> tuple[np.ndarray, dict]:
    """挑出要做沉金的高光区。

    打分 = 亮度（亮部反光最明显）+ 梯度（边缘/轮廓有金属描边的观感）。
    按分数从高到低吃进掩膜，直到面积达到目标比例，再做形态学收边 + 小碎块过滤。
    返回 (mask, stats) —— mask 是布尔图，尺寸与 rgb 相同。
    """
    lum = _luma(rgb)
    inside = lum[figure]
    if inside.size == 0:
        return np.zeros(figure.shape, dtype=bool), {"goldPct": 0.0, "regions": 0}
    # 亮度归一化到主体内部（避免整图过亮/过暗时阈值失效）
    lo, hi = float(np.percentile(inside, 55)), float(np.percentile(inside, 99))
    lum_n = np.clip((lum - lo) / max(1e-6, hi - lo), 0.0, 1.0)

    grad = _gradient_mag(lum)
    gcap = float(np.percentile(grad[figure], 97)) or 1.0
    grad_n = np.clip(grad / gcap, 0.0, 1.0)

    # 沉金必须挑**高光**，不是「整体亮」——否则整片亮背景会被吃掉（实测踩过两次）。
    # 判据：像素亮度 相对 它周围大尺度亮度 的超出量（局部对比）。
    # 这样纯平涂的背景（自己比自己也亮不到哪去）得 0 分，
    # 而宝石、眼瞳、金属边、亮部小色块会明显突出。
    big = Image.fromarray((np.clip(lum, 0, 255)).astype(np.uint8), "L").filter(
        ImageFilter.GaussianBlur(radius=max(8.0, 3.0 * px_per_mm)))
    base = np.asarray(big, dtype=np.float32)
    local = lum.astype(np.float32) - base          # >0 表示比周围亮
    hi = float(np.percentile(local[figure], 99.5)) or 1.0
    local_n = np.clip(local / hi, 0.0, 1.0)

    score = 0.75 * local_n + 0.25 * np.clip(grad_n, 0, 1)
    score[local <= 0] = 0.0                        # 不比周围亮的，直接排除
    score[~figure] = 0.0

    block_mask = None
    stats_note = {}
    if strategy == "accents":
        # 「金色配饰」策略：只管色相像金属的地方（宝石镶边、发饰、纽扣、武器）。
        # 关键改动（2026-11-29）：**按连通块整体选**，不再按像素 top-K。
        # 以前按像素吃满目标面积，结果把背景里的碎亮点也吃进来 → 满画面撒金点
        # （greenhat / frieren 实测各 60 颗）。现在要求「成块的配饰」：
        #   面积 0.5–40 mm²、bbox 填充率 ≥0.35、块级均分高，最多取 10 块。
        cand = warm_candidates(rgb, figure)
        if cand.sum() < figure.sum() * 0.005:
            # 没有金属色候选 = 这张图没有明确金饰。**不退回高光策略**：
            # 高光是「哪里亮挑哪里」，在浅色/白底图上会把背景碎亮点一起吃掉，
            # 成品是满画面撒金点（greenhat / frieren 实测都是这样）。
            # 宁可这张图不出金，让 AI/用户改用 card / goldOutline / 人工指定区域。
            return (np.zeros(figure.shape, dtype=bool),
                    {"goldPct": 0.0, "regions": 0,
                     "skipped": "无金属色候选，判定没有明确金饰"
                                "（建议 card / goldOutline，或用 candidates 人工指认区域）"})
        else:
            lbl, regs = label_components(cand & figure)
            picked = []
            for r in regs:
                area_mm2 = r["pixels"] / (px_per_mm ** 2)
                if area_mm2 < 0.50 or area_mm2 > 40.0:
                    continue
                x0, y0, x1, y1 = r["bbox"]
                bbox_mm2 = ((x1 - x0 + 1) * (y1 - y0 + 1)) / (px_per_mm ** 2)
                if bbox_mm2 <= 0 or area_mm2 / bbox_mm2 < 0.35:
                    continue
                m = lbl == r["label"]
                picked.append({"areaMm2": area_mm2, "score": float(score[m].mean()),
                               "mask": m})
            if not picked:
                return (np.zeros(figure.shape, dtype=bool),
                        {"goldPct": 0.0, "regions": 0,
                         "skipped": "候选全是碎点，判定无明确金饰"
                                    "（建议 clean / card，或人工 --gold-mask-image）"})
            picked.sort(key=lambda d: -d["score"])
            acc_px = 0.0
            picks = []
            for d in picked[:10]:
                picks.append(d)
                acc_px += d["mask"].sum()
                if acc_px >= figure.sum() * max(0.0, gold_pct) / 100.0:
                    break
            block_mask = np.zeros(figure.shape, dtype=bool)
            for d in picks:
                block_mask |= d["mask"]
            stats_note = {"accentBlocks": len(picks),
                          "accentAreas": [round(d["areaMm2"], 2) for d in picks]}
    elif strategy == "innerFrame":
        # 内嵌金框：**四条独立矩形边**（不是环形）。
        # 为什么不用环：环是「带内孔的多边形」，而写 EDA / 预览都按
        # 「单个闭合多边形填充」处理，内孔会被一起填满 → 环带变实心圆盘
        # （frieren 那张连改三版都是实心金，就是卡在这）。
        # 四条边天然没有孔，最稳。
        # 另外：不能贴板边做「包边」—— 工厂先切割再镀铜，会留空隙。
        m_px = INNER_FRAME_MARGIN_MM * px_per_mm
        wd_px = INNER_FRAME_WIDTH_MM * px_per_mm
        h_px, w_px = figure.shape
        ring = np.zeros((h_px, w_px), dtype=bool)
        x0, x1 = int(m_px), int(w_px - m_px)
        y0, y1 = int(m_px), int(h_px - m_px)
        t = max(2, int(wd_px))
        if x1 - x0 > 2 * t and y1 - y0 > 2 * t:
            ring[y0:y0 + t, x0:x1] = True          # 下
            ring[y1 - t:y1, x0:x1] = True          # 上
            ring[y0:y1, x0:x0 + t] = True          # 左
            ring[y0:y1, x1 - t:x1] = True          # 右
        score = np.where(ring & figure, 1.0, 0.0)
    elif strategy == "outline":
        # 金线描边：沿主体轮廓内外各一小段（用距离变换取等距带）
        band = max(2, int(round(0.28 * px_per_mm)))   # 总带宽 ≈0.56mm
        dist = _distance_to_edge(figure)
        # 轮廓附近：距离板外/内边界都近的窄带
        edge_band = (dist > 0) & (dist <= band)
        score = np.where(edge_band, 1.0, 0.0)

    board_area = float(figure.sum())
    target = board_area * max(0.0, gold_pct) / 100.0
    if target <= 0:
        return np.zeros(figure.shape, dtype=bool), {"goldPct": 0.0, "regions": 0}

    if block_mask is not None:
        # 配饰块策略：形状已由连通块决定，绝不能再走 top-K / 收边 / filter_blobs，
        # 否则刚挑出来的 10 个块会被重新打散成碎点。
        mask = block_mask & figure
    elif strategy in ("innerFrame", "outline"):
        # 几何策略：形状已由几何决定（环带/描边），score 只有 0/1。
        # 二分法和 top-K 在这里都不适用（分数只有两档），直接用阈值取。
        mask = (score > 0.5) & figure
    else:
        # 精确取 top-K：按分数排序后吃掉前 K 个像素，K 由目标面积决定。
        # 不用二分阈值 —— 满幅图的分数分布很平，二分会在 q=50 卡住、面积失控。
        k = int(round(target))
        flat = score.ravel()
        if k >= flat.size:
            mask = figure.copy()
        else:
            sel = np.argpartition(flat, -k)[-k:]
            mask = np.zeros(flat.size, dtype=bool)
            mask[sel] = True
            mask = mask.reshape(score.shape) & figure

    if block_mask is None:
        # 收边策略按形状分类：
        #   - 块状策略（highlights）：先腐蚀去细毛刺、再膨胀回体积
        #   - 线状策略（innerFrame）：**绝不能收边**，
        #     环带只有 1.2mm 宽，腐蚀+膨胀会把内外壁各扩 0.4mm，细环被填成实心
        #     （实测：frieren 的 innerFrame 5.7% → 91%）
        if strategy in ("innerFrame", "outline"):
            mask = mask & figure
        else:
            r_open = max(2, int(round(0.45 * px_per_mm)))
            r_grow = max(1, int(round(0.40 * px_per_mm)))
            mask = _morph(_morph(mask, r_open, False), r_grow, True)
            mask &= figure

        # 丢小碎块：先按最小可用面积过滤，如果块数仍太多就逐步提高门槛，
        # 让块数落到 RENDER 上限内（块太碎会被工厂套准吃掉，图元也会爆）。
        mask = _morph(mask, max(1, int(round(0.25 * px_per_mm))), True)
        if strategy not in ("innerFrame", "outline"):
            mask = _filter_blobs(mask, px_per_mm, GOLD_MIN_AREA_MM2, max_blocks=80)
        # 几何策略**跳过 _filter_blobs**：
        # 它用「单个多边形回填」重建掩膜，会把环带的内孔一起填满 → 实心圆盘。
    kept = len(_build_edge_loops(mask))

    stats = {
        "goldPct": round(float(mask.sum()) / board_area * 100, 2),
        "regions": kept,
        "thresholdNote": "亮度 65% + 梯度 35% 加权，按目标比例二分",
    }
    if stats_note:
        stats.update(stats_note)
    return mask, stats


def load_external_gold_mask(path: Path, target_size: tuple[int, int],
                            threshold: int = 127) -> np.ndarray:
    """读一张外部蒙版图（白=沉金），缩放对齐到靶图。

    用途：自动挑选沉金位置精度有限（头发高光、白袖子容易被误选），
    所以允许 AI 看图后给出蒙版、或用户手绘蒙版，交给这里精确执行。
    蒙版可以是任意尺寸，按最近邻缩放（保持硬边，避免出现半透明边界）。
    """
    im = Image.open(path)
    im.load()
    if im.mode in ("RGBA", "LA"):
        # 带 alpha 的蒙版：alpha 当掩膜
        a = im.convert("RGBA").getchannel("A")
        if a.getextrema()[0] == 255:
            a = im.convert("L")
    else:
        a = im.convert("L")
    if a.size != target_size:
        a = a.resize(target_size, Image.NEAREST)
    return np.asarray(a) > threshold


def _requantize_ignoring_transparent(rgb: np.ndarray, alpha_l: np.ndarray,
                                     colors: int, dither: bool) -> tuple[np.ndarray, list]:
    """量化时**不让透明区参与调色板**。

    症状：先挖透明再 quantize，透明区的黑色会被 MEDIANCUT 收进调色板，
    产生一大片 RGB(0,0,0) 的不透明黑块（实测 118k 像素，看着像漏洞）。
    做法：把透明像素先用最近的可见像素颜色填上（简单膨填），量化完再设回透明索引。
    """
    n = max(2, min(256, colors))
    vis = alpha_l > 127
    work = rgb.copy()
    if vis.any() and not vis.all():
        # 迭代膨填：每轮用已知邻居补空洞，最多 64 轮
        filled = vis.copy()
        for _ in range(64):
            empty = ~filled
            if not empty.any():
                break
            shifted = np.zeros_like(work)
            acc = np.zeros(filled.shape, dtype=np.bool_)
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                src = np.roll(filled, (dy, dx), axis=(0, 1))
                vals = np.roll(work, (dy, dx), axis=(0, 1))
                take = empty & src & ~acc
                shifted[take] = vals[take]
                acc |= src
            work[empty & acc] = shifted[empty & acc]
            filled |= (empty & acc)
        work[~filled] = 255
    quant = Image.fromarray(work, "RGB").quantize(
        colors=n, method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.FLOYDSTEINBERG if dither else Image.Dither.NONE)
    pal = list(quant.getpalette() or [])[: n * 3]
    idx = np.asarray(quant, dtype=np.uint8).copy()
    return idx, pal


def polygons_to_mask(polys: list, w_mm: float, h_mm: float,
                     w_px: int, h_px: int) -> np.ndarray:
    """多边形（mm，Y 向上）→ 像素掩膜。

    换算必须与 `gold_polygons()` 的 `y_px → hpx - y_mm*ppm` 互逆：
        x_px = x_mm / w_mm * w_px
        y_px = h_px - y_mm / h_mm * h_px
    早期版本把两者写了不同公式，导致挖洞与铺金完全错位
    （实测：透明区与金多边形重合仅 76 像素 / 6.4 万）。
    """
    img = Image.new("L", (w_px, h_px), 0)
    d = ImageDraw.Draw(img)
    for poly in polys:
        pts = [(x / w_mm * w_px, h_px - y / h_mm * h_px) for x, y in poly]
        if len(pts) >= 3:
            d.polygon(pts, fill=255)
    return np.asarray(img) > 127


def reconcile_gold(gold_mask: np.ndarray, w_mm: float, h_mm: float,
                   px_per_mm: float) -> tuple[list, np.ndarray]:
    """把掩膜收敛成「多边形 + 与之严格一致的新掩膜」。

    返回 (polys, mask)。polys 拿去铺铜/开窗，mask 拿去挖位图 —— 两者同源，
    所以永远不会出现「挖了洞但没铺金」的黑块。
    """
    polys = gold_polygons(gold_mask, px_per_mm)
    if not polys:
        return [], np.zeros(gold_mask.shape, dtype=bool)
    h_px, w_px = gold_mask.shape
    mask = polygons_to_mask(polys, w_mm, h_mm, w_px, h_px)
    return polys, mask


def _filter_blobs(mask: np.ndarray, px_per_mm: float, min_area_mm2: float,
                  max_blocks: int = 80) -> np.ndarray:
    """按块面积过滤：最小面积 + 块数上限（超了就抬门槛，保留最大的那些）。"""
    cur = min_area_mm2
    for _ in range(8):
        loops = _build_edge_loops(mask)
        sizes = []
        for lp in loops:
            if len(lp) < 4:
                continue
            a = 0.0
            for i in range(len(lp)):
                x1, y1 = lp[i]
                x2, y2 = lp[(i + 1) % len(lp)]
                a += x1 * y2 - x2 * y1
            sizes.append((abs(a) / 2 / (px_per_mm ** 2), lp))
        if not sizes:
            return np.zeros(mask.shape, dtype=bool)
        sizes.sort(key=lambda t: -t[0])
        keep = [t for t in sizes if t[0] >= cur][:max_blocks]
        if keep:
            img = Image.new("L", (mask.shape[1], mask.shape[0]), 0)
            d = ImageDraw.Draw(img)
            for _, lp in keep:
                d.polygon([(float(x), float(y)) for (x, y) in lp], fill=255)
            out = mask & (np.asarray(img) > 127)
            if out.any():
                return out
        cur *= 2.0
    return np.zeros(mask.shape, dtype=bool)


def pick_gold_regions(rgb: np.ndarray, alpha: np.ndarray | None, px_per_mm: float,
                      gold_pct: float) -> tuple[np.ndarray, dict]:
    figure, _ = derive_figure(rgb, alpha)
    return pick_gold_from_figure(rgb, figure, px_per_mm, gold_pct)


def pick_gold_from_figure(rgb: np.ndarray, figure: np.ndarray, px_per_mm: float,
                          gold_pct: float, strategy: str = "highlights") -> tuple[np.ndarray, dict]:
    """挑出要做沉金的高光区。

    打分 = 亮度（亮部反光最明显）+ 梯度（边缘/轮廓有金属描边的观感）。
    按分数从高到低吃进掩膜，直到面积达到目标比例，再做形态学收边 + 小碎块过滤。
    返回 (mask, stats) —— mask 是布尔图，尺寸与 rgb 相同。
    """
    lum = _luma(rgb)
    inside = lum[figure]
    if inside.size == 0:
        return np.zeros(figure.shape, dtype=bool), {"goldPct": 0.0, "regions": 0}
    # 亮度归一化到主体内部（避免整图过亮/过暗时阈值失效）
    lo, hi = float(np.percentile(inside, 55)), float(np.percentile(inside, 99))
    lum_n = np.clip((lum - lo) / max(1e-6, hi - lo), 0.0, 1.0)

    grad = _gradient_mag(lum)
    gcap = float(np.percentile(grad[figure], 97)) or 1.0
    grad_n = np.clip(grad / gcap, 0.0, 1.0)

    # 沉金必须挑**高光**，不是「整体亮」——否则整片亮背景会被吃掉（实测踩过两次）。
    # 判据：像素亮度 相对 它周围大尺度亮度 的超出量（局部对比）。
    # 这样纯平涂的背景（自己比自己也亮不到哪去）得 0 分，
    # 而宝石、眼瞳、金属边、亮部小色块会明显突出。
    big = Image.fromarray((np.clip(lum, 0, 255)).astype(np.uint8), "L").filter(
        ImageFilter.GaussianBlur(radius=max(8.0, 3.0 * px_per_mm)))
    base = np.asarray(big, dtype=np.float32)
    local = lum.astype(np.float32) - base          # >0 表示比周围亮
    hi = float(np.percentile(local[figure], 99.5)) or 1.0
    local_n = np.clip(local / hi, 0.0, 1.0)

    score = 0.75 * local_n + 0.25 * np.clip(grad_n, 0, 1)
    score[local <= 0] = 0.0                        # 不比周围亮的，直接排除
    score[~figure] = 0.0

    block_mask = None
    stats_note = {}
    if strategy == "accents":
        # 「金色配饰」策略：只管色相像金属的地方（宝石镶边、发饰、纽扣、武器）。
        # 关键改动（2026-11-29）：**按连通块整体选**，不再按像素 top-K。
        # 以前按像素吃满目标面积，结果把背景里的碎亮点也吃进来 → 满画面撒金点
        # （greenhat / frieren 实测各 60 颗）。现在要求「成块的配饰」：
        #   面积 0.5–40 mm²、bbox 填充率 ≥0.35、块级均分高，最多取 10 块。
        cand = warm_candidates(rgb, figure)
        if cand.sum() < figure.sum() * 0.005:
            # 没有金属色候选 = 这张图没有明确金饰。**不退回高光策略**：
            # 高光是「哪里亮挑哪里」，在浅色/白底图上会把背景碎亮点一起吃掉，
            # 成品是满画面撒金点（greenhat / frieren 实测都是这样）。
            # 宁可这张图不出金，让 AI/用户改用 card / goldOutline / 人工指定区域。
            return (np.zeros(figure.shape, dtype=bool),
                    {"goldPct": 0.0, "regions": 0,
                     "skipped": "无金属色候选，判定没有明确金饰"
                                "（建议 card / goldOutline，或用 candidates 人工指认区域）"})
        else:
            lbl, regs = label_components(cand & figure)
            picked = []
            for r in regs:
                area_mm2 = r["pixels"] / (px_per_mm ** 2)
                if area_mm2 < 0.50 or area_mm2 > 40.0:
                    continue
                x0, y0, x1, y1 = r["bbox"]
                bbox_mm2 = ((x1 - x0 + 1) * (y1 - y0 + 1)) / (px_per_mm ** 2)
                if bbox_mm2 <= 0 or area_mm2 / bbox_mm2 < 0.35:
                    continue
                m = lbl == r["label"]
                picked.append({"areaMm2": area_mm2, "score": float(score[m].mean()),
                               "mask": m})
            if not picked:
                return (np.zeros(figure.shape, dtype=bool),
                        {"goldPct": 0.0, "regions": 0,
                         "skipped": "候选全是碎点，判定无明确金饰"
                                    "（建议 clean / card，或人工 --gold-mask-image）"})
            picked.sort(key=lambda d: -d["score"])
            acc_px = 0.0
            picks = []
            for d in picked[:10]:
                picks.append(d)
                acc_px += d["mask"].sum()
                if acc_px >= figure.sum() * max(0.0, gold_pct) / 100.0:
                    break
            block_mask = np.zeros(figure.shape, dtype=bool)
            for d in picks:
                block_mask |= d["mask"]
            stats_note = {"accentBlocks": len(picks),
                          "accentAreas": [round(d["areaMm2"], 2) for d in picks]}
    elif strategy == "innerFrame":
        # 内嵌金框：贴着**主体外沿**往里的一条环带。
        # **不能做包边**：官方/社区实测「先切割再镀铜」会在板边留空隙，
        # 所以金框必须离板边有距离（用 INNER_FRAME_MARGIN_MM 内缩）。
        #
        # 踩过的坑：早期按「画布矩形边」算距离，而 figure 只覆盖主体（占画面 39%），
        # 边距一加就全都落到 figure 外 → 金框面积 0（zoro 那张就是）。
        # 正解：用 figure 自身的距离变换找外沿，再往里取环带。
        margin_px = max(2, int(round(INNER_FRAME_MARGIN_MM * px_per_mm)))
        width_px = max(3, int(round(INNER_FRAME_WIDTH_MM * px_per_mm)))
        dist = _distance_to_edge(figure, max_iter=margin_px + width_px + 4)
        inner = max(1, dist.max() - margin_px)
        frame_mask = (dist > inner - width_px) & (dist <= inner) & figure
        score = np.where(frame_mask, 1.0, 0.0)
    elif strategy == "outline":
        # 金线描边：沿主体轮廓内外各一小段（用距离变换取等距带）
        band = max(2, int(round(0.28 * px_per_mm)))   # 总带宽 ≈0.56mm
        dist = _distance_to_edge(figure)
        # 轮廓附近：距离板外/内边界都近的窄带
        edge_band = (dist > 0) & (dist <= band)
        score = np.where(edge_band, 1.0, 0.0)

    board_area = float(figure.sum())
    target = board_area * max(0.0, gold_pct) / 100.0
    if target <= 0:
        return np.zeros(figure.shape, dtype=bool), {"goldPct": 0.0, "regions": 0}

    if block_mask is not None:
        # 配饰块策略：形状已由连通块决定，绝不能再走 top-K / 收边 / filter_blobs，
        # 否则刚挑出来的 10 个块会被重新打散成碎点。
        mask = block_mask & figure
    elif strategy in ("innerFrame", "outline"):
        # 几何策略：形状已由几何决定（环带/描边），score 只有 0/1。
        # 二分法和 top-K 在这里都不适用（分数只有两档），直接用阈值取。
        mask = (score > 0.5) & figure
    else:
        # 精确取 top-K：按分数排序后吃掉前 K 个像素，K 由目标面积决定。
        # 不用二分阈值 —— 满幅图的分数分布很平，二分会在 q=50 卡住、面积失控。
        k = int(round(target))
        flat = score.ravel()
        if k >= flat.size:
            mask = figure.copy()
        else:
            sel = np.argpartition(flat, -k)[-k:]
            mask = np.zeros(flat.size, dtype=bool)
            mask[sel] = True
            mask = mask.reshape(score.shape) & figure

    if block_mask is None:
        # 收边策略按形状分类：
        #   - 块状策略（highlights）：先腐蚀去细毛刺、再膨胀回体积
        #   - 线状策略（innerFrame）：**绝不能收边**，
        #     环带只有 1.2mm 宽，腐蚀+膨胀会把内外壁各扩 0.4mm，细环被填成实心
        #     （实测：frieren 的 innerFrame 5.7% → 91%）
        if strategy in ("innerFrame", "outline"):
            mask = mask & figure
        else:
            r_open = max(2, int(round(0.45 * px_per_mm)))
            r_grow = max(1, int(round(0.40 * px_per_mm)))
            mask = _morph(_morph(mask, r_open, False), r_grow, True)
            mask &= figure

        # 丢小碎块：先按最小可用面积过滤，如果块数仍太多就逐步提高门槛，
        # 让块数落到 RENDER 上限内（块太碎会被工厂套准吃掉，图元也会爆）。
        mask = _morph(mask, max(1, int(round(0.25 * px_per_mm))), True)
        if strategy not in ("innerFrame", "outline"):
            mask = _filter_blobs(mask, px_per_mm, GOLD_MIN_AREA_MM2, max_blocks=80)
        # 几何策略**跳过 _filter_blobs**：
        # 它用「单个多边形回填」重建掩膜，会把环带的内孔一起填满 → 实心圆盘。
    kept = len(_build_edge_loops(mask))

    stats = {
        "goldPct": round(float(mask.sum()) / board_area * 100, 2),
        "regions": kept,
        "thresholdNote": "亮度 65% + 梯度 35% 加权，按目标比例二分",
    }
    if stats_note:
        stats.update(stats_note)
    return mask, stats


def load_external_gold_mask(path: Path, target_size: tuple[int, int],
                            threshold: int = 127) -> np.ndarray:
    """读一张外部蒙版图（白=沉金），缩放对齐到靶图。

    用途：自动挑选沉金位置精度有限（头发高光、白袖子容易被误选），
    所以允许 AI 看图后给出蒙版、或用户手绘蒙版，交给这里精确执行。
    蒙版可以是任意尺寸，按最近邻缩放（保持硬边，避免出现半透明边界）。
    """
    im = Image.open(path)
    im.load()
    if im.mode in ("RGBA", "LA"):
        # 带 alpha 的蒙版：alpha 当掩膜
        a = im.convert("RGBA").getchannel("A")
        if a.getextrema()[0] == 255:
            a = im.convert("L")
    else:
        a = im.convert("L")
    if a.size != target_size:
        a = a.resize(target_size, Image.NEAREST)
    return np.asarray(a) > threshold


def _requantize_ignoring_transparent(rgb: np.ndarray, alpha_l: np.ndarray,
                                     colors: int, dither: bool) -> tuple[np.ndarray, list]:
    """量化时**不让透明区参与调色板**。

    症状：先挖透明再 quantize，透明区的黑色会被 MEDIANCUT 收进调色板，
    产生一大片 RGB(0,0,0) 的不透明黑块（实测 118k 像素，看着像漏洞）。
    做法：把透明像素先用最近的可见像素颜色填上（简单膨填），量化完再设回透明索引。
    """
    n = max(2, min(256, colors))
    vis = alpha_l > 127
    work = rgb.copy()
    if vis.any() and not vis.all():
        # 迭代膨填：每轮用已知邻居补空洞，最多 64 轮
        filled = vis.copy()
        for _ in range(64):
            empty = ~filled
            if not empty.any():
                break
            shifted = np.zeros_like(work)
            acc = np.zeros(filled.shape, dtype=np.bool_)
            for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                src = np.roll(filled, (dy, dx), axis=(0, 1))
                vals = np.roll(work, (dy, dx), axis=(0, 1))
                take = empty & src & ~acc
                shifted[take] = vals[take]
                acc |= src
            work[empty & acc] = shifted[empty & acc]
            filled |= (empty & acc)
        work[~filled] = 255
    quant = Image.fromarray(work, "RGB").quantize(
        colors=n, method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.FLOYDSTEINBERG if dither else Image.Dither.NONE)
    pal = list(quant.getpalette() or [])[: n * 3]
    idx = np.asarray(quant, dtype=np.uint8).copy()
    return idx, pal


def _reconcile_mask(mask: np.ndarray, px_per_mm: float,
                    max_blocks: int = 80) -> np.ndarray:
    """让「位图挖空」与「铺金多边形」用同一份形状。

    做法：把掩膜多边形化（与 gold_polygons 完全相同的过滤/简化流程），
    再把多边形回填成像素图。这样挖掉多少就一定铺多少，
    不会出现「挖了洞但多边形被面积过滤掉」的黑洞（实测踩过）。
    """
    polys = gold_polygons(mask, px_per_mm)
    if not polys:
        return np.zeros(mask.shape, dtype=bool)
    h, w = mask.shape
    img = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(img)
    for poly in polys:
        pts = [(x * px_per_mm, (mask.shape[0] / px_per_mm - y) * px_per_mm)
               for x, y in poly]
        if len(pts) >= 3:
            d.polygon(pts, fill=255)
    return np.asarray(img) > 127


def knock_out(mask: np.ndarray, gold: np.ndarray, feather_px: int = 0) -> np.ndarray:
    """把沉金区从位图里挖掉（变成透明 = 不印），让底下露铜/沉金。"""
    out = mask.copy()
    if feather_px > 0:
        out &= ~_morph(gold, feather_px, True)
    else:
        out &= ~gold
    return out


def gold_polygons(gold: np.ndarray, px_per_mm: float) -> list:
    """沉金掩膜 → mm 多边形（Y 向上），供 EDA 画铜 + 开窗。"""
    loops = _build_edge_loops(gold)
    hpx = gold.shape[0]
    polys = []
    for lp in loops:
        if len(lp) < 4:
            continue
        sp = _dp(lp, 0.02 * px_per_mm)
        mm = [[round(x / px_per_mm, 3), round((hpx - y) / px_per_mm, 3)] for (x, y) in sp]
        mm = _merge_short(mm, 0.12)
        if len(mm) < 3:
            continue
        if len(mm) >= 4:
            mm = _chaikin(mm, 2)
            mm = _dp(mm, 0.02)
        polys.append([[round(q[0], 3), round(q[1], 3)] for q in mm])
    return polys


# ── 镂空（挖槽）───────────────────────────────────────────────────
# 实测（2026-11-28）：板框层 layer 11 可以画多个闭合回路，
# 导出 GKO 时外框是主轮廓、其余回路原样输出，嘉立创按内轮廓挖槽。
# 关键限制（官方）：
#   - 最小非金属化槽宽 1.0mm，小于按 1.0mm 处理
#   - 槽长必须 > 2 × 槽宽
#   - 直角做不出（锣刀是圆的），内角需圆角
#   - 槽边离焊盘/铜 ≥0.2mm
CUTOUT_MIN_SLOT_MM = 1.0
CUTOUT_EDGE_CLEARANCE_MM = 0.3   # 镂空到板边留 0.3mm（官方 0.2，取严）
CUTOUT_INK_INSET_MM = 0.3        # 彩印在位图里内缩 0.3mm，避免边缘断墨


def star_polygon(cx: float, cy: float, r_out: float, r_in: float,
                 points: int = 5, rot_deg: float = -90.0) -> list:
    """星形多边形（默认尖朝上）。"""
    pts = []
    for i in range(points * 2):
        a = math.radians(rot_deg + i * 180.0 / points)
        r = r_out if i % 2 == 0 else r_in
        pts.append([round(cx + r * math.cos(a), 3), round(cy + r * math.sin(a), 3)])
    return pts


def circle_points(cx: float, cy: float, r: float, seg: int = 32) -> list:
    return [[round(cx + r * math.cos(2 * math.pi * i / seg), 3),
             round(cy + r * math.sin(2 * math.pi * i / seg), 3)] for i in range(seg)]


def rounded_rect_points(x: float, y: float, w: float, h: float,
                        r: float, seg: int = 8) -> list:
    """圆角矩形（左上角 x,y 起，宽 w 高 h）。"""
    r = max(0.0, min(r, w / 2 - 0.01, h / 2 - 0.01))
    if r <= 0:
        return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]
    corners = [(x + w - r, y + r, -90), (x + w - r, y + h - r, 0),
               (x + r, y + h - r, 90), (x + r, y + r, 180)]
    pts = []
    for cx, cy, st in corners:
        for i in range(seg + 1):
            a = math.radians(st + 90.0 * i / seg)
            pts.append([round(cx + r * math.cos(a), 3), round(cy + r * math.sin(a), 3)])
    return pts


def validate_cutouts(cutouts: list, w_mm: float, h_mm: float) -> list[str]:
    """检查镂空是否满足官方最小尺寸/间距，返回警告列表（不抛错）。"""
    warns = []
    for i, c in enumerate(cutouts):
        xs = [q[0] for q in c["points"]]
        ys = [q[1] for q in c["points"]]
        bw, bh = max(xs) - min(xs), max(ys) - min(ys)
        short = min(bw, bh)
        long_ = max(bw, bh)
        ratio = long_ / max(short, 1e-6)
        if short < CUTOUT_MIN_SLOT_MM:
            warns.append(f"镂空#{i + 1}「{c['kind']}」最窄 {short:.2f}mm < 官方下限 "
                         f"{CUTOUT_MIN_SLOT_MM}mm，工厂会按 {CUTOUT_MIN_SLOT_MM}mm 处理，形状会变形")
        # 「槽长 > 2×槽宽」只适用于长条槽；星形/圆孔等紧凑形（长宽比<1.4）不适用
        elif ratio > 1.4 and long_ < 2 * short:
            warns.append(f"镂空#{i + 1}「{c['kind']}」长条槽长宽比 {ratio:.2f} < 2:1")
        if (min(xs) < CUTOUT_EDGE_CLEARANCE_MM or min(ys) < CUTOUT_EDGE_CLEARANCE_MM
                or max(xs) > w_mm - CUTOUT_EDGE_CLEARANCE_MM
                or max(ys) > h_mm - CUTOUT_EDGE_CLEARANCE_MM):
            over = max(CUTOUT_EDGE_CLEARANCE_MM - min(xs),
                       CUTOUT_EDGE_CLEARANCE_MM - min(ys),
                       max(xs) - (w_mm - CUTOUT_EDGE_CLEARANCE_MM),
                       max(ys) - (h_mm - CUTOUT_EDGE_CLEARANCE_MM))
            tag = "超出板框" if over > CUTOUT_EDGE_CLEARANCE_MM else "距板边过近"
            warns.append(f"镂空#{i + 1}「{c['kind']}」{tag}（越界 {over:.2f}mm），"
                         f"会让实际板面大于标称尺寸，必须修")
    return warns


def knock_out_cutouts(figure: np.ndarray, cutouts: list, w_mm: float, h_mm: float,
                      px_per_mm: float, inset_mm: float = CUTOUT_INK_INSET_MM) -> np.ndarray:
    """把镂空区从彩印位图里挖掉（并内缩 inset，避免边缘断墨）。"""
    if not cutouts:
        return figure
    img = Image.new("L", (figure.shape[1], figure.shape[0]), 0)
    d = ImageDraw.Draw(img)
    for c in cutouts:
        pts = [(x / w_mm * figure.shape[1], (1 - y / h_mm) * figure.shape[0])
               for x, y in c["points"]]
        if len(pts) >= 3:
            d.polygon(pts, fill=255)
    hole = np.asarray(img) > 127
    # 镂空比实际挖槽小一圈（ink inset），防止油墨悬空
    inset_px = max(0, int(round(inset_mm * px_per_mm)))
    if inset_px > 0:
        hole = _morph(hole, inset_px, False)
    return figure & ~hole


def heart_points(cx: float, cy: float, r: float, seg: int = 48) -> list:
    """心形（参数方程归一化到半径 r）。尖朝下，适合挂件/告白牌。"""
    pts = []
    for i in range(seg):
        t = 2 * math.pi * i / seg
        x = 16 * math.sin(t) ** 3
        y = 13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)
        pts.append([round(cx + x / 16 * r, 3), round(cy + y / 16 * r, 3)])
    return pts


def crescent_points(cx: float, cy: float, r: float, seg: int = 40) -> list:
    """弯月：外弧 + 内弧反向拼成一个闭合轮廓（不是两个圆做布尔）。"""
    pts = []
    for i in range(seg + 1):
        a = math.radians(-90 + 180 * i / seg)
        pts.append([round(cx + r * math.cos(a), 3), round(cy + r * math.sin(a), 3)])
    for i in range(seg + 1):
        a = math.radians(90 - 180 * i / seg)
        pts.append([round(cx + 0.62 * r * math.cos(a), 3), round(cy + 0.9 * r * math.sin(a), 3)])
    return pts


def load_cutout_spec(path: Path, w_mm: float, h_mm: float) -> list:
    """读自定义镂空 JSON。

    格式（坐标 mm，原点左下，Y 向上）：
      {"cutouts": [{"kind": "heart", "points": [[x,y], ...]}, ...]}
    也接受 `{"cutouts": [{"kind":"heart","shape":"heart","cx":..,"cy":..,"r":..}]}` 这类参数式。
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("cutouts") if isinstance(data, dict) else data
    out = []
    for i, it in enumerate(items or []):
        # 坐标数组优先；没有才走 shape 参数式。
        # 判据必须是「列表」——`points` 键在 star 里曾经被误用作顶点数（int），会炸。
        if isinstance(it.get("points"), (list, tuple)):
            pts = [[round(float(p[0]), 3), round(float(p[1]), 3)] for p in it["points"]]
        else:
            shape = str(it.get("shape") or it.get("kind") or "").lower()
            cx = float(it.get("cx", w_mm / 2))
            cy = float(it.get("cy", h_mm / 2))
            r = float(it.get("r", min(w_mm, h_mm) * 0.08))
            if shape == "heart":
                pts = heart_points(cx, cy, r)
            elif shape in ("crescent", "moon"):
                pts = crescent_points(cx, cy, r)
            elif shape in ("circle", "dot"):
                pts = circle_points(cx, cy, r)
            elif shape in ("rect", "roundedRect"):
                pw = float(it.get("w", 2 * r))
                ph = float(it.get("h", 2 * r))
                pts = rounded_rect_points(cx - pw / 2, cy - ph / 2, pw, ph,
                                          float(it.get("radius", 0.0)))
            elif shape == "star":
                # 注意：顶点数用 numPoints，不能用 points —— 那个键是坐标数组
                pts = star_polygon(cx, cy, r, r * float(it.get("innerRatio", 0.42)),
                                   int(it.get("numPoints", 5)))
            else:
                raise SystemExit(f"自定义镂空 #{i + 1}：不认识的 shape={shape!r}"
                                 "（heart / crescent / circle / rect / star，或直接给 points）")
        if len(pts) < 3:
            continue
        out.append({"kind": str(it.get("kind") or it.get("shape") or "custom"),
                    "points": pts})
    return out


def make_cutouts(kind: str, w_mm: float, h_mm: float, px_per_mm: float,
                 figure: np.ndarray | None = None,
                 spec_path: Path | None = None) -> list:
    """按 preset 生成镂空列表。

    kind: none / cornerStars / moons / scattered / custom（配 spec_path）
    底层能力是「板框层任意闭合回路」，预设只是常用形状；要别的形状就给自定义 JSON。
    """
    if spec_path is not None:
        return load_cutout_spec(spec_path, w_mm, h_mm)
    if kind in (None, "", "none"):
        return []
    out = []
    if kind == "cornerStars":
        # 四角星：**必须整颗落在板内**。
        # 早期版本把星心放在 pad 位置、半径 10%，星尖会伸出板外 0.5mm，
        # 实测导致 GKO 边界比标称板面大 0.55mm（独立校验器抓出来的）。
        r_out = min(w_mm, h_mm) * 0.085
        r_in = r_out * 0.42
        # 星心到板边的最小距离 = 星尖半径 + 边距
        pad = r_out + max(1.2, min(w_mm, h_mm) * 0.04)
        for cx, cy in ((pad, h_mm - pad), (w_mm - pad, h_mm - pad),
                       (pad, pad), (w_mm - pad, pad)):
            pts = star_polygon(cx, cy, r_out, r_in)
            xs = [q[0] for q in pts]
            ys = [q[1] for q in pts]
            if min(xs) < CUTOUT_EDGE_CLEARANCE_MM or min(ys) < CUTOUT_EDGE_CLEARANCE_MM:
                continue
            if max(xs) > w_mm - CUTOUT_EDGE_CLEARANCE_MM:
                continue
            if max(ys) > h_mm - CUTOUT_EDGE_CLEARANCE_MM:
                continue
            out.append({"kind": "star", "points": pts})
    elif kind == "moons":
        # 顶部一弯月（用两个圆做差，这里用多边形近似：外圆 + 内圆反向）
        cx, cy = w_mm / 2, h_mm - min(w_mm, h_mm) * 0.12
        r = min(w_mm, h_mm) * 0.09
        out.append({"kind": "moon", "points": circle_points(cx, cy, r)})
    elif kind == "scattered":
        # 沿画面暗部撒小圆孔（当星点/光点）
        cols = max(3, int(w_mm / 12))
        rows = max(3, int(h_mm / 12))
        r = max(0.6, min(w_mm, h_mm) * 0.015)
        for i in range(cols):
            for j in range(rows):
                if (i + j) % 2:
                    continue
                cx = w_mm * (i + 1) / (cols + 1)
                cy = h_mm * (j + 1) / (rows + 1)
                out.append({"kind": "dot", "points": circle_points(cx, cy, max(r, 0.55))})
    return out


def _frame_polys(w_mm: float, h_mm: float,
                 margin_mm: float = INNER_FRAME_MARGIN_MM,
                 width_mm: float = INNER_FRAME_WIDTH_MM) -> list:
    """内嵌金框 → 四条独立矩形（各自闭合，两两之间留缝）。

    为什么不用「一个环形多边形」：写 EDA 与预览都是「单多边形填充」，
    环的内孔会被一起填满 → 环带变成实心圆盘（实测连改三版都是实心金）。
    拆成四条边若首尾相接，_build_edge_loops 又会连成一个闭合环 → 同样问题。
    所以四条边之间留 1‰ 板宽的缝，保证它们是 4 个独立轮廓。
    """
    m, t = margin_mm, width_mm
    gap = max(0.05, min(w_mm, h_mm) * 0.001)
    x0, x1 = m, w_mm - m
    y0, y1 = m, h_mm - m
    bars = [
        [[x0, y0], [x1, y0], [x1, y0 + t], [x0, y0 + t]],
        [[x0, y1 - t], [x1, y1 - t], [x1, y1], [x0, y1]],
        [[x0, y0 + t + gap], [x0 + t, y0 + t + gap],
         [x0 + t, y1 - t - gap], [x0, y1 - t - gap]],
        [[x1 - t, y0 + t + gap], [x1, y0 + t + gap],
         [x1, y1 - t - gap], [x1 - t, y1 - t - gap]],
    ]
    return [[[round(q[0], 3), round(q[1], 3)] for q in bar] for bar in bars]


def board_polygon(w_mm: float, h_mm: float, radius_mm: float, seg: int = 8) -> list:
    """圆角矩形板框（Y 向上，逆时针，坐标 0..w / 0..h）。radius=0 → 直角矩形。

    角心坐标是**绝对值**（如右上角心 (w-r, h-r)），圆弧按 0°→90°→180°→270°→360° 递增，
    这样点序天然闭环、不会自交（自交会让 PIL/EDA 把板框画歪成平行四边形）。
    """
    r = max(0.0, min(radius_mm, w_mm / 2 - 0.01, h_mm / 2 - 0.01))
    if r <= 0:
        return [[0.0, 0.0], [round(w_mm, 3), 0.0], [round(w_mm, 3), round(h_mm, 3)],
                [0.0, round(h_mm, 3)]]
    corners = [
        (w_mm - r, h_mm - r, 0),      # 右上：东 → 北
        (r, h_mm - r, 90),            # 左上：北 → 西
        (r, r, 180),                  # 左下：西 → 南
        (w_mm - r, r, 270),           # 右下：南 → 东
    ]
    pts: list[list[float]] = []
    for cx, cy, start_deg in corners:
        for i in range(seg + 1):
            a = math.radians(start_deg + 90.0 * i / seg)
            pts.append([round(cx + r * math.cos(a), 3), round(cy + r * math.sin(a), 3)])
    out: list[list[float]] = []
    for q in pts:
        if not out or abs(out[-1][0] - q[0]) > 1e-6 or abs(out[-1][1] - q[1]) > 1e-6:
            out.append(q)
    if len(out) > 1 and abs(out[0][0] - out[-1][0]) < 1e-6 and abs(out[0][1] - out[-1][1]) < 1e-6:
        out.pop()
    return out


def _to_path(poly: list, ox: float, oy: float, close: bool = False) -> str:
    """多边形 → EDA 的 path 数组。

    `close=True` 时在末尾补回首点：**板框与镂空必须闭合**，
    否则 EDA 画出来的是开口折线，导出 GKO 后回路不闭合
    （实测：不补首点时首尾相距 104mm，工厂按开口判断）。
    """
    out = []
    for i, (x, y) in enumerate(poly):
        mx = round((ox + x) * MM2MIL, 2)
        my = round((oy + y) * MM2MIL, 2)
        out.append(f"{mx},{my}" if i == 0 else f"'L',{mx},{my}")
    if close and poly:
        mx = round((ox + poly[0][0]) * MM2MIL, 2)
        my = round((oy + poly[0][1]) * MM2MIL, 2)
        out.append(f"'L',{mx},{my}")
    return "[" + ",".join(out) + "]"


# ══════════════════════════════════════════════════════════════════════
# write.js
# ══════════════════════════════════════════════════════════════════════

def build_js(art, outline, hole, hole_dia, sides, offset_x, offset_y,
             gold_polys: list | None = None, cutouts: list | None = None,
             silk_mark: bool = True) -> str:
    w_mm, h_mm = art["widthMm"], art["heightMm"]
    uri = "data:image/png;base64," + base64.b64encode(art["pngBytes"]).decode("ascii")
    L = []
    A = L.append
    A("// 彩印板写入脚本（由 jlc_colorful.py 生成）")
    A("// 位图对象 → 丝印层（3=顶 / 4=底）。导出时 getGerberFile(name, true) 才出 FCTS/FCBS。")
    A("const out = { image: false, bottom: false, outline: false, hole: false,"
      " goldCopper: 0, goldMask: 0, cutouts: 0, silkMark: false, err: [] };")
    A("const uri = " + json.dumps(uri) + ";")
    A(f"const W = {round(w_mm * MM2MIL, 2)}, H = {round(h_mm * MM2MIL, 2)};")
    A(f"const X = {round(offset_x * MM2MIL, 2)}, TOP_Y = {round((offset_y + h_mm) * MM2MIL, 2)};")
    A("")
    A("try {")
    A("  await eda.pcb_PrimitiveObject.create(3, X, TOP_Y, uri, W, H, 0, false, 'color-top.png', true);")
    A("  out.image = true;")
    A("} catch (e) { out.err.push('top: ' + String(e && e.message).slice(0, 120)); }")
    if sides == "both":
        A("try {")
        A("  await eda.pcb_PrimitiveObject.create(4, X, TOP_Y, uri, W, H, 0, true, 'color-bot.png', true);")
        A("  out.bottom = true;")
        A("} catch (e) { out.err.push('bot: ' + String(e && e.message).slice(0, 120)); }")
    A("")
    A("try {")
    A(f"  const bo = eda.pcb_MathPolygon.createPolygon({_to_path(outline, offset_x, offset_y, close=True)});")
    A("  // 板框用最细线宽：线宽会向外扩，粗了会让实测尺寸比标称大")
    A("  const bp = await eda.pcb_PrimitivePolyline.create('', 11, bo, 0.05, false);")
    A("  out.outline = !!bp;")
    A("} catch (e) { out.err.push('outline: ' + String(e && e.message).slice(0, 120)); }")
    if cutouts:
        A("")
        A("// 镂空：板框层(layer 11)上的独立闭合回路，导出后由工厂挖槽")
        A("// 实测：circle/多边形都能正确出 GKO（圆弧走 G03）")
        for c in cutouts:
            A("try {")
            A(f"  const cpoly = eda.pcb_MathPolygon.createPolygon({_to_path(c['points'], offset_x, offset_y, close=True)});")
            A("  await eda.pcb_PrimitivePolyline.create('', 11, cpoly, 0.05, false);")
            A("  out.cutouts++;")
            A("} catch (e) { out.err.push('cutout: ' + String(e && e.message).slice(0, 100)); }")

    if gold_polys:
        A("")
        A("// 沉金高光：同一份掩膜 → 顶层铜(layer 1) + 顶层阻焊开窗(layer 5)")
        A("// 位图里这些区域已被挖成透明（不印油墨），所以成品就是沉金反光")
        A("const goldFill = async (layer, pathArr) => {")
        A("  try {")
        A("    const poly = eda.pcb_MathPolygon.createPolygon(pathArr);")
        A("    const pl = await eda.pcb_PrimitivePolyline.create('', layer, poly, 1, false);")
        A("    await pl.convertToFill();")
        A("    return true;")
        A("  } catch (e) { out.err.push('gold' + layer + ': ' + String(e && e.message).slice(0, 100)); return false; }")
        A("};")
        for poly in gold_polys:
            path = _to_path(poly, offset_x, offset_y)
            A(f"if (await goldFill(1, {path})) out.goldCopper++;")
            A(f"if (await goldFill(5, {path})) out.goldMask++;")
    if hole:
        hx = w_mm / 2
        hy = h_mm - HOLE_EDGE_MM
        A("")
        A("try {")
        A(f"  const c = eda.pcb_MathPolygon.createPolygon(['CIRCLE', {round((offset_x + hx) * MM2MIL, 2)},"
          f" {round((offset_y + hy) * MM2MIL, 2)}, {round(hole_dia / 2 * MM2MIL, 2)}]);")
        A("  await eda.pcb_PrimitiveFill.create(12, c, '', 0, 0, false);")
        A("  out.hole = true;")
        A("} catch (e) { out.err.push('hole: ' + String(e && e.message).slice(0, 120)); }")
    # 客编豁免（官方文档原文）：设计里**有字符层**时，CAM 把客编/单号加到丝印层；
    # 彩印不按 Gerber 生产 → 成品实际没有客编。若**没有字符层**（只有图片），
    # CAM 会把客编放到阻焊开窗层 → 成品带客编，且无法指定位置。
    # 所以放一个白色小字在底部白边里当「字符层占位」：即使被印出来也是白字压白底。
    # 线宽必须 ≥0.15mm（丝印工艺下限，校验器会拦 <0.15 的 D 码）；
    # 字高 1.2mm / 线宽 0.16mm 是「能印出来且不显眼」的组合。
    sm_x = round((offset_x + 1.0) * MM2MIL, 2)
    sm_y = round((offset_y + 1.2) * MM2MIL, 2)
    if silk_mark:
        A("")
        A("// 客编豁免占位字符（官方：有字符层时客编进丝印层，彩印不印 Gerber → 成品无客编）")
        A("try {")
        A(f"  await eda.pcb_PrimitiveString.create(3, {sm_x}, {sm_y}, 'ART', 'default', "
          f"{round(1.2 * MM2MIL, 2)}, {round(0.16 * MM2MIL, 2)}, 3, 0, false, 0, false, false);")
        A("  out.silkMark = true;")
        A("} catch (e) { out.err.push('silkMark: ' + String(e && e.message).slice(0, 120)); }")
    A("")
    A("await eda.pcb_Document.save();")
    A("return out;")
    return "\n".join(L)


# ══════════════════════════════════════════════════════════════════════
# 效果图（本机渲染）
# ══════════════════════════════════════════════════════════════════════

BOARD_WHITE = (246, 245, 242)
OUTLINE_COLOR = (120, 120, 124)
BACKDROP = (24, 24, 26)


GOLD_FILL = (212, 175, 55)
GOLD_EDGE = (168, 132, 32)


def render_preview(art, outline, path: Path, padding_mm: float = 4.0, ppm: float = 10.0,
                   hole_dia: float = 0.0, gold_polys: list | None = None,
                   cutouts: list | None = None) -> None:
    w_mm, h_mm = art["widthMm"], art["heightMm"]
    W = int((w_mm + padding_mm * 2) * ppm)
    H = int((h_mm + padding_mm * 2) * ppm)
    canvas = Image.new("RGB", (W, H), BACKDROP)

    # 注意：P 模式图带 `transparency` 索引时，直接 convert("RGBA") 会把
    # 透明区变成不透明黑 —— PIL 不会自动应用 transparency 信息。
    # 必须先按索引手工造 alpha，否则沉金/镂空区会被黑块盖住（实测踩过）。
    _src = Image.open(io.BytesIO(art["pngBytes"]))
    if _src.mode == "P" and "transparency" in _src.info:
        t_idx = _src.info["transparency"]
        _idx = np.asarray(_src, dtype=np.uint8)
        _alpha = np.where(_idx == t_idx, 0, 255).astype(np.uint8)
        art_img = _src.convert("RGB").convert("RGBA")
        art_img.putalpha(Image.fromarray(_alpha, "L"))
    else:
        art_img = _src.convert("RGBA")
    # alpha 必须单独用 NEAREST 缩放：LANCZOS 会把 0/255 混成半透明，
    # 透明区会被"填平"，合成时露出 RGB 黑底（实测：6.4 万透明像素只剩 9.8k）。
    _tw, _th = max(1, int(w_mm * ppm)), max(1, int(h_mm * ppm))
    _rgb_s = art_img.convert("RGB").resize((_tw, _th), Image.LANCZOS)
    _a_s = art_img.getchannel("A").resize((_tw, _th), Image.NEAREST)
    art_img = _rgb_s.convert("RGBA")
    art_img.putalpha(_a_s)

    board = Image.new("RGBA", art_img.size, BOARD_WHITE + (255,))
    # 先铺沉金，再叠彩印。
    # 沉金用**gold-mask**（真正被挖成金的那块），不能用「位图所有透明像素」：
    # 透明底源图的背景本来就是透明的，用 alpha 当金层会把整个背景涂成金色
    # （实测：crocodile 真金 0.65%，预览却涂了 51% 的板面）。
    # 只有「挖金产生的透明」才是金，背景透明是白阻焊。
    if gold_polys:
        if art.get("goldFromAlpha", True):
            a_ch = np.asarray(art_img)[:, :, 3]
            gm = art.get("goldMask")
            if gm is not None:
                # 用 gold-mask 缩放到预览尺寸（NEAREST 保硬边）
                gm_img = Image.fromarray((gm * 255).astype(np.uint8), "L").resize(
                    (art_img.size[0], art_img.size[1]), Image.NEAREST)
                gold_sel = np.asarray(gm_img) > 127
            else:
                gold_sel = a_ch < 128
            hole = np.zeros(gold_sel.shape, dtype=bool)
            if cutouts:
                _hm = Image.new("L", gold_sel.shape[::-1], 0)
                _hd = ImageDraw.Draw(_hm)
                for c in cutouts:
                    _pts = [(x / w_mm * gold_sel.shape[1],
                             (1 - y / h_mm) * gold_sel.shape[0]) for x, y in c["points"]]
                    if len(_pts) >= 3:
                        _hd.polygon(_pts, fill=255)
                hole = np.asarray(_hm) > 127
            gimg = np.zeros((art_img.size[1], art_img.size[0], 3), dtype=np.uint8)
            gimg[:, :] = GOLD_FILL
            gmask_np = np.where(gold_sel & ~hole, 255, 0).astype(np.uint8)
            gold_layer = Image.fromarray(gimg, "RGB").convert("RGBA")
            gold_layer.putalpha(Image.fromarray(gmask_np, "L"))
            board.alpha_composite(gold_layer)
        else:
            # 几何策略（innerFrame / 金线）：金按多边形画
            gimg = Image.new("RGBA", art_img.size, (0, 0, 0, 0))
            gd = ImageDraw.Draw(gimg)
            for poly in gold_polys:
                pts = [(x / w_mm * art_img.size[0],
                        (1 - y / h_mm) * art_img.size[1]) for x, y in poly]
                if len(pts) >= 3:
                    gd.polygon(pts, fill=GOLD_FILL + (255,), outline=GOLD_EDGE + (255,))
            board.alpha_composite(gimg)
    board.alpha_composite(art_img)

    # 按板框裁切（圆角处油墨会被裁掉）
    wpx, hpx = art_img.size
    clip = Image.new("L", (wpx, hpx), 0)
    ImageDraw.Draw(clip).polygon(
        [(x / art["widthMm"] * wpx, (1 - y / art["heightMm"]) * hpx) for x, y in outline], fill=255)
    board.putalpha(clip)

    canvas.paste(board, (int(padding_mm * ppm), int(padding_mm * ppm)), board)

    d = ImageDraw.Draw(canvas)
    pts = [((padding_mm + x) * ppm, (padding_mm + (h_mm - y)) * ppm) for x, y in outline]
    if len(pts) >= 2:
        d.line(pts + [pts[0]], fill=OUTLINE_COLOR, width=2)
    if cutouts:
        for c in cutouts:
            pts = [((padding_mm + x) * ppm, (padding_mm + (art["heightMm"] - y)) * ppm)
                   for x, y in c["points"]]
            if len(pts) >= 3:
                d.polygon(pts, fill=BACKDROP)
                d.line(pts + [pts[0]], fill=OUTLINE_COLOR, width=2)

    if hole_dia > 0:
        cx = (padding_mm + art["widthMm"] / 2) * ppm
        cy = (padding_mm + HOLE_EDGE_MM) * ppm
        r = hole_dia / 2 * ppm
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=BACKDROP)
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=OUTLINE_COLOR)
    canvas.save(path)


# ══════════════════════════════════════════════════════════════════════
# 子命令
# ══════════════════════════════════════════════════════════════════════

def cmd_pipeline(src: Path, out: Path, width_mm: float, colors: int, px_per_mm: float,
                 dither: bool, hole: bool, hole_dia: float, sides: str,
                 offset_x: float, offset_y: float, js: Path | None, png: Path | None,
                 margin: float, corner_mm: float, craft: str = DEFAULT_CRAFT,
                 gold_pct: float | None = None, gold_strategy: str | None = None,
                 gold_mask_path: Path | None = None,
                 gold_region_ids: list[int] | None = None,
                 cutout_kind: str = "none",
                 backplate: str | None = None,
                 backplate_inset_mm: float | None = None,
                 backplate_radius_mm: float | None = None,
                 keyline: str | None = None,
                 keyline_width_mm: float | None = None,
                 silk_mark: bool = True,
                 cutout_spec: Path | None = None) -> int:
    out.mkdir(parents=True, exist_ok=True)
    log(f"源图: {src}")
    rgb, alpha = load_source(src)
    box, method = subject_box(rgb, alpha, margin)
    log(f"  源图 {rgb.shape[1]}x{rgb.shape[0]}, alpha={'有' if alpha is not None else '无'}, "
        f"取主体方式={method}")

    preset = CRAFT_PRESETS.get(craft) or CRAFT_PRESETS[DEFAULT_CRAFT]
    gp = preset["goldPct"] if gold_pct is None else gold_pct
    gs = preset["goldStrategy"] if gold_strategy is None else gold_strategy
    if gs == "none":
        gp = 0.0
    if gs == "innerFrame":
        gp = 0.0            # 金框是几何图形，**不能**挖位图（挖了整块主体变白）
    bp = preset.get("backplate") if backplate is None else backplate
    bp_inset = (preset.get("backplateInsetMm", BACKPLATE_DEFAULT_INSET_MM)
                if backplate_inset_mm is None else backplate_inset_mm)
    bp_radius = (preset.get("backplateRadiusMm", BACKPLATE_DEFAULT_RADIUS_MM)
                 if backplate_radius_mm is None else backplate_radius_mm)
    kl = preset.get("keyline") if keyline is None else keyline
    kw = (preset.get("keylineWidthMm", KEYLINE_WIDTH_MM)
          if keyline_width_mm is None else keyline_width_mm)
    if bp and str(bp).lower() in ("none", "off"):
        bp = None
    if kl and str(kl).lower() in ("none", "off"):
        kl = None
    log(f"  方案: {preset['name']}（金块 {gp}% / {gs}；卡片底 {bp or '无'}；金线 {kl or '无'}）")

    art = fit_budget(rgb, alpha, box, width_mm, colors, px_per_mm, dither, gp, gs,
                     gold_mask_path, gold_region_ids,
                     bp, bp_inset, bp_radius, kl, kw)

    # 镂空：生成几何 + 把位图对应区域挖掉（内缩，避免断墨）
    cutouts = make_cutouts(cutout_kind, art["widthMm"], art["heightMm"], art["pxPerMm"],
                           art.get("figureMask"), cutout_spec)
    cutout_warns: list[str] = []
    if cutouts:
        cutout_warns = validate_cutouts(cutouts, art["widthMm"], art["heightMm"])
        for w in cutout_warns:
            log(f"  ! {w}")
        # 在**当前 alpha** 上挖镂空（不能再用主体掩膜：卡片底会把主体掩膜以外的区域
        # 重新变回透明，整块深色底会被挖没）。流程：读现有透明索引 → 加镂空孔。
        src_img = Image.open(io.BytesIO(art["pngBytes"]))
        if src_img.mode != "P":
            raise SystemExit("内部错误：彩印位图应为 P 模式")
        idx = np.asarray(src_img, dtype=np.uint8).copy()
        pal = list(src_img.getpalette() or [])
        if "transparency" in src_img.info:
            trans_idx = int(src_img.info["transparency"])
            alpha_mask = idx != trans_idx
        else:
            trans_idx = len(pal) // 3
            pal = pal + [0, 0, 0]
            alpha_mask = np.ones(idx.shape, dtype=bool)
        all_px = np.ones(alpha_mask.shape, dtype=bool)
        holes = knock_out_cutouts(all_px, cutouts, art["widthMm"], art["heightMm"],
                                  art["pxPerMm"])
        alpha_mask &= holes
        idx[~alpha_mask] = trans_idx
        out_img = Image.fromarray(idx, "P")
        out_img.putpalette(pal)
        buf = io.BytesIO()
        out_img.save(buf, format="PNG", optimize=True, transparency=trans_idx)
        art["pngBytes"] = buf.getvalue()
        art["transparent"] = True
        log(f"  镂空 {len(cutouts)} 个（{cutout_kind}）")
    log(f"  板面 {art['widthMm']} x {art['heightMm']} mm（矩形{'圆角' if corner_mm > 0 else ''}）")
    log(f"  位图 {art['wPx']}x{art['hPx']} px = {art['pxPerMm']} px/mm, {art['colors']} 色, "
        f"{len(art['pngBytes']) / 1024:.0f} KB, 透明={'是' if art['transparent'] else '否'}")

    (out / "color-top.png").write_bytes(art["pngBytes"])
    if sides == "both":
        Image.open(io.BytesIO(art["pngBytes"])).transpose(
            Image.Transpose.FLIP_LEFT_RIGHT).save(out / "color-bot.png", optimize=True)

    outline = board_polygon(art["widthMm"], art["heightMm"], corner_mm)

    # 沉金：一份掩膜 → PNG 挖透明 + mm 多边形（铜/开窗），天然对位
    gold_stats = art.get("goldStats") or {"goldPct": 0.0, "regions": 0}
    gold_polys = art.get("goldPolys") or []
    gold_strokes = art.get("goldStrokes") or []
    # 纯金线 / 卡片底 / 金框这类「几何 + 显式多边形」方案不能用 alpha 当金层
    # （alpha 里还有大片留白），预览必须按多边形画。
    art["goldFromAlpha"] = bool(gs in ("accents", "highlights")
                                and not gold_strokes
                                and not art.get("backplate"))
    if gs == "innerFrame":
        # 金框：不挖位图（挖了必错），只铺铜 + 开窗；四条独立边
        gold_polys = _frame_polys(art["widthMm"], art["heightMm"])
        area = sum((b[1][0] - b[0][0]) * (b[2][1] - b[1][1]) for b in gold_polys)
        gold_stats = {
            "goldPct": round(area / (art["widthMm"] * art["heightMm"]) * 100, 2),
            "regions": len(gold_polys),
        }
    if gold_strokes:
        # 描边 → ribbon 四边形串（EDA 单多边形填充没有孔洞，环带必须切片）
        stroke_polys: list = []
        for st in gold_strokes:
            stroke_polys.extend(ribbon_quads(st["points"], st["widthMm"],
                                             st.get("closed", True)))
        gold_polys = list(gold_polys) + stroke_polys
        gold_stats = dict(gold_stats)
        gold_stats["strokePolygons"] = len(stroke_polys)
        gold_stats["goldPct"] = round(gold_stats.get("goldPct", 0.0)
                                      + gold_stats.get("keylinePct", 0.0), 2)
    if gold_stats.get("skipped"):
        log(f"  ! 未出沉金：{gold_stats['skipped']}")
    if gold_polys:
        extra = (f"（金线 {gold_stats.get('keylinePct', 0)}% / "
                 f"{len(gold_strokes)} 条 / {len(gold_polys)} 块切片）" if gold_strokes else "")
        log(f"  沉金 {gold_stats.get('goldPct', 0)}% 板面 / {len(gold_polys)} 个多边形{extra}")
        (out / "gold.json").write_text(
            json.dumps({"polys": gold_polys, "stats": gold_stats}, ensure_ascii=False),
            encoding="utf-8")
        if art.get("goldMask") is not None:
            gmask = Image.fromarray((art["goldMask"] * 255).astype(np.uint8), "L")
            gmask.save(out / "gold-mask.png")

    js_path = js or (out / "write.js")
    js_path.write_text(build_js(art, outline, hole, hole_dia, sides, offset_x, offset_y,
                                gold_polys, cutouts, silk_mark), encoding="utf-8")
    log(f"  写出 {js_path}")

    if png:
        render_preview(art, outline, png, hole_dia=hole_dia if hole else 0.0,
                       gold_polys=gold_polys, cutouts=cutouts)
        log(f"  效果图 {png}")

    spec = {
        "mode": "colorful",
        "source": str(src),
        "shape": "rect",
        "widthMm": art["widthMm"],
        "heightMm": art["heightMm"],
        "cornerRadiusMm": corner_mm,
        "sides": sides,
        "pxPerMm": art["pxPerMm"],
        "nearestFeatureMm": round(25.4 / art["pxPerMm"], 3),
        "colors": art["colors"],
        "transparent": art["transparent"],
        "pngBytes": len(art["pngBytes"]),
        "estimatedFctsBytes": int(len(art["pngBytes"]) * 1.33),
        "pngWithinLimit": len(art["pngBytes"]) <= 1_500_000,
        # FCBM（Mark 点文件）不是每次都有，具体规则未定论：导出后按实际 zip 内容检查
        "fcbmExpected": None,
        "figureMethod": method or "unknown",
        "craft": craft,
        "craftName": preset["name"],
        "goldStrategy": gs,
        "goldPct": gold_stats.get("goldPct", 0.0),
        # 注意区分两个数：
        #   goldRegions  = 轮廓段数（_build_edge_loops 数出来的，一块配饰可能有多段）
        #   goldBlocks   = 真正选中的配饰块数（AI 判断「这块是金饰」时看这个）
        "goldRegions": gold_stats.get("regions", 0),
        "goldBlocks": gold_stats.get("accentBlocks"),
        "goldBlockAreasMm2": gold_stats.get("accentAreas"),
        "goldSkipped": gold_stats.get("skipped"),
        "goldPolygons": len(gold_polys),
        "backplate": art.get("backplate"),
        "keyline": kl,
        "keylineWidthMm": round(kw, 3) if kl else None,
        "goldStrokeCount": len(gold_strokes),
        "goldStrokePolygons": gold_stats.get("strokePolygons", 0),
        "silkMark": bool(silk_mark),
        "cutoutKind": cutout_kind,
        "cutoutCount": len(cutouts),
        "cutoutWarnings": cutout_warns,
        "hole": bool(hole),
        "holeDiameterMm": hole_dia if hole else None,
        # 彩印强制工艺（校验器与下单清单共用）
        "finish": "enig",
        "maskColor": "white",
        "outerCopperOz": 1,
        "goldThicknessU": 1,
        "layers": 2,
    }
    (out / "spec.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "outline.json").write_text(json.dumps({"outline": outline}, ensure_ascii=False),
                                     encoding="utf-8")
    order = [
        f"# 下单清单：{out.name}（付费彩印）",
        "",
        "## 板子",
        f"尺寸 {art['widthMm']} × {art['heightMm']} mm（矩形{'圆角' if corner_mm > 0 else ''}）",
        f"层数 2 层 / 板厚 1.6 mm / 外层铜 1oz / 金厚 1U\"",
        "阻焊 **白色** / 焊盘喷镀 **沉金 ENIG** / 字符工艺 **嘉立创EDA彩色丝印**",
        f"面数 {'双面（底面已镜像）' if sides == 'both' else '单面'}",
        f"挂孔 {hole_dia} mm NPTH" if hole else "无挂孔",
        "",
        "## 沉金高光（一图两工艺）",
    ]
    if gold_strokes:
        order += [
            f"金色描边 {len(gold_strokes)} 条（{kl}，可见宽 {kw}mm）",
            "做法：沿剪影/卡片边压金线——位图挖 0.40mm 透明 + 铜线 + 开窗 0.64mm",
            "两条边是 ribbon 切片（EDA 单多边形填充没有孔洞，环带必须切成小四边形）",
        ]
    if art.get("backplate"):
        bpi = art["backplate"]
        order += [
            f"卡片底色 {bpi['color']}（离板边 {bpi['insetMm']}mm，圆角 {bpi['radiusMm']}mm）",
            "做法：透明区铺一层深色油墨当「卡纸」，最外留白边；不需要额外工艺",
        ]
    if cutouts:
        order += [
            f"镂空 {len(cutouts)} 个（{cutout_kind}）",
            "做法：板框层上的独立闭合回路，工厂按内轮廓挖槽；彩印位图已内缩 0.3mm 防断墨",
            "官方下限：最小槽宽 1.0mm、槽长 >2×槽宽、内角无法做直角",
        ]
    if gold_polys:
        order += [
            f"沉金面积 {gold_stats.get('goldPct', 0)}% 板面 / {len(gold_polys)} 块",
            "做法：位图里这些区域挖成透明（不印油墨），同位置顶层铺铜 + 阻焊开窗 → 成品沉金反光",
            "参考件实测：小樱雨牌 11.8%/401 块，银狼彩 13.3%/51 块，风瑾彩 10.4%/126 块",
        ]
    else:
        order += ["无（纯彩印，图案全部由油墨表现）"]
    order += [
        "",
        "## 彩印数据",
        f"送印图 color-top.png{' / color-bot.png' if sides == 'both' else ''}",
        f"位图 {art['wPx']}×{art['hPx']} px = {art['pxPerMm']} px/mm，{art['colors']} 色，"
        f"{len(art['pngBytes']) / 1024:.0f} KB",
        f"预估 FCTS {len(art['pngBytes']) * 1.33 / 1024:.0f} KB（实测 ≈1.33×位图字节）",
        "",
        "## 下单时必须这样选",
        "1. 阻焊颜色 → 白色（彩印强制）",
        "2. 焊盘喷镀 → 沉金（彩印强制）",
        "3. 高级选项 → 字符工艺 → 嘉立创EDA彩色丝印（区块默认折叠，要展开）",
        "4. 板面标志 → 不加标志（加标志收 10 元）",
        "5. 拼板若用 V-CUT 必须 ≥70×70 mm，否则改邮票孔",
        "",
        "## 注意",
        "- 彩印不能用普通免费打样券，需彩色丝印券（30/50 元档）",
        "- 客编：官方规则——设计里**有字符层**时客编进丝印层，彩印不按 Gerber 产 → 成品无客编。"
        "本脚本已自动放一个 1mm 占位小字（底部白边，白字压白底）",
        "- 彩印数据不跟随 Gerber 微调；超容差会直接不生成",
        f"- FCBM（Mark 点文件）：{'会生成' if min(art['widthMm'], art['heightMm']) >= 52 else '不会生成（最短边 <52 mm）'}",
        "",
        "## 文件",
        f"Gerber: gerber.zip（含 FCTS/FCBS/FCBO{'/FCBM' if min(art['widthMm'], art['heightMm']) >= 52 else ''}）",
        "效果图: final.png",
        "EDA 工程: project/",
    ]
    (out / "order.md").write_text("\n".join(order) + "\n", encoding="utf-8")
    log(f"  写入 {out / 'order.md'}")
    log(f"  写入 {out / 'spec.json'}")
    log(f"  {'双面' if sides == 'both' else '单面'}彩印，预估 FCTS "
        f"{len(art['pngBytes']) * 1.33 / 1024:.0f} KB")

    return 0


# ══════════════════════════════════════════════════════════════════════
# EDA 落地：建工程 → 建板 → 跑 write.js → 导出带彩印的 Gerber
# ══════════════════════════════════════════════════════════════════════

VERIFY_JS = r"""
const o = { name:null, uuid:null, objs:0, lines:0, tried:[], err:null };
const sleep = ms => new Promise(r => setTimeout(r, ms));
try {
  const want = __WANT__ || "";
  const pcbs = (await eda.dmt_Pcb.getAllPcbsInfo()) || [];
  const order = [];
  const hit = pcbs.find(p => p.uuid === want);
  if (hit) order.push(hit);
  for (const p of pcbs) if (!hit || p.uuid !== hit.uuid) order.push(p);
  for (const p of order) {
    let objs = 0, lines = 0;
    try {
      await eda.dmt_EditorControl.openDocument(p.uuid);
      try { await eda.dmt_EditorControl.waitForDocumentReady(); } catch (e) {}
      await sleep(1600);
      const a = await eda.pcb_PrimitiveObject.getAll();
      const b = await eda.pcb_PrimitivePolyline.getAll();
      objs = Array.isArray(a) ? a.length : 0;
      lines = Array.isArray(b) ? b.length : 0;
    } catch (e) {}
    o.tried.push({ pcb: p.uuid, objs, lines });
    if (objs > 0 || lines > 0) {
      o.name = p.name; o.uuid = p.uuid; o.objs = objs; o.lines = lines;
      break;
    }
  }
} catch (e) { o.err = String(e && e.message); }
return o;
"""


def _splice_write(js_text: str) -> str:
    """把 write.js 拼进一个驱动器脚本。

    不能 `new Function(...)`：编辑器渲染进程有 CSP，实测报 "Function is not a constructor"。
    只能「同一段脚本体里前后顺序执行」，所以把 write.js 里的 `out` 变量整体改名为 `wo`
    （按标识符边界替换，'outline' 之类不受影响），并去掉末尾 `return out;`。
    早期按 out.xxx 逐个枚举替换，新增 out.goldCopper 时就漏了 → "out is not defined"。
    """
    body = re.sub(r"\bout\b", "wo", js_text)
    body = re.sub(r"^[ \t]*return[ \t]+wo[ \t]*;[ \t]*$", "// (return 已由驱动器接管)",
                  body, flags=re.MULTILINE)
    return body


def _run_invoke(exe: str, session_id: str, code: str, timeout_s: int = 300) -> dict:
    import subprocess
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
        f.write(code)
        tmp = f.name
    try:
        r = subprocess.run(
            [exe, "invoke", "--session", session_id, "--ext-uuid", "eda",
             "--timeout", str(timeout_s * 1000), "--code-file", tmp],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s + 60,
        )
    finally:
        try:
            Path(tmp).unlink()
        except OSError:
            pass
    out = (r.stdout or "").strip()
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{") and '"ok"' in line:
            data = json.loads(line)
            if isinstance(data.get("value"), dict):
                return data["value"]
            return {"ok": data.get("ok"), "raw": data}
    raise SystemExit(f"EDA invoke 没有返回可解析结果：{(out or r.stderr or '')[:400]}")


def cmd_eda(session_id: str, proj_dir: Path, project_name: str,
            timeout_s: int = 300) -> int:
    from project import default_eda_projects_dir, find_lceda

    proj_dir = proj_dir.resolve()   # EDA 侧按绝对路径落盘，相对路径会落到编辑器 cwd
    exe = find_lceda()
    if exe is None:
        print(json.dumps({"ok": False, "error": "找不到 lceda-pro（需要 EasyEDA Pro 桌面版 ≥4.1.60）"},
                         ensure_ascii=False))
        return 1
    js_path = proj_dir / "write.js"
    if not js_path.exists():
        print(json.dumps({"ok": False, "error": f"缺少 {js_path}"}, ensure_ascii=False))
        return 1

    name = project_name or (proj_dir.name + "_colorful")
    gerber_path = proj_dir / "gerber.zip"
    driver = (
        "const report = { project:null, board:null, pcb:null, write:null, gerber:null, err:null, errs:[] };\n"
        "const sleep = ms => new Promise(r => setTimeout(r, ms));\n"
        "const poll = async (fn, timeoutMs, stepMs) => {\n"
        "  const t0 = Date.now();\n"
        "  for (;;) {\n"
        "    let v = null;\n"
        "    try { v = await fn(); } catch (e) {}\n"
        "    if (v) return v;\n"
        "    if (Date.now() - t0 > timeoutMs) return null;\n"
        "    await sleep(stepMs || 600);\n"
        "  }\n"
        "};\n"
        "try {\n"
        f"  report.project = await eda.dmt_Project.createProject({json.dumps(name)}, {json.dumps(name)});\n"
        "  if (!report.project) throw new Error('createProject 返回空');\n"
        "  await poll(async () => await eda.dmt_Project.getProjectInfo(report.project), 20000);\n"
        "  await poll(async () => await eda.dmt_Project.openProject(report.project), 20000);\n"
        "  await poll(async () => { const c = await eda.dmt_Project.getCurrentProjectInfo(); return c && c.uuid === report.project ? c : null; }, 20000);\n"
        "  await sleep(2000);\n"
        # 用「板子(Board)」拿 PCB：createPcb() 只建游离 PCB，游离 PCB 不挂板，
        # 窗口里就只剩项目树、没有可编辑文档（实测踩过）。
        "  let boards = await eda.dmt_Board.getAllBoardsInfo();\n"
        "  if (!boards || !boards.length) {\n"
        "    await eda.dmt_Board.createBoard();\n"
        "    await sleep(2500);\n"
        "    boards = await eda.dmt_Board.getAllBoardsInfo();\n"
        "  }\n"
        "  if (!boards || !boards.length) throw new Error('工程里没有可用板子');\n"
        "  report.board = boards[0].name;\n"
        "  report.pcb = boards[0].pcb && boards[0].pcb.uuid;\n"
        "  if (!report.pcb) throw new Error('板子没有关联 PCB');\n"
        "  await eda.dmt_EditorControl.openDocument(report.pcb);\n"
        "  try { await eda.dmt_EditorControl.waitForDocumentReady(); } catch (e) {}\n"
        "  await poll(async () => { const i = await eda.dmt_Pcb.getCurrentPcbInfo(); return i && i.uuid === report.pcb ? i : null; }, 20000);\n"
        "  await sleep(1500);\n"
        + _splice_write(js_path.read_text(encoding="utf-8")) + "\n"
        "  report.write = wo;\n"
        "  await eda.pcb_Document.save();\n"
        "  try { await eda.dmt_EditorControl.zoomToAllPrimitives(); } catch (e) {}\n"
        "  await sleep(400);\n"
        "  await sleep(1200);\n"
        "  const f = await poll(async () => await eda.pcb_ManufactureData.getGerberFile('Colorful', true), 30000, 1000);\n"
        "  if (!f) { report.errs.push('getGerberFile 返回 null（PCB 文档未就绪）'); }\n"
        "  else {\n"
        "    report.gerber = f.size;\n"
        f"    await eda.sys_FileSystem.saveFileToFileSystem({json.dumps(str(gerber_path).replace(chr(92), '/'))}, f);\n"
        "  }\n"
        "} catch (e) { report.err = String(e && e.message); }\n"
        "return report;\n"
    )

    # EDA 的 invoke 有 **1 MiB 代码上限**（实测 CODE_TOO_LARGE）。
    # 位图 base64 会把它顶爆：760 KB 的 PNG → 1.0 MB 的 write.js。
    # 对策：先把位图落到磁盘，脚本里只传**文件路径**，让 EDA 自己读。
    log(f"EDA: 建工程 {name} …")
    if len(driver.encode("utf-8")) > 1_048_000:
        raise SystemExit(
            f"写 EDA 的脚本 {len(driver.encode('utf-8')) / 1024 / 1024:.2f} MB 超过 EDA 的 "
            "1 MiB 上限（CODE_TOO_LARGE）。请调小 --px-per-mm 或 --colors 重新生成。")
    res = _run_invoke(exe, session_id, driver, timeout_s)

    # 导出后直接看 zip 里到底有没有彩印四件套（不靠尺寸猜）
    fcbm = None
    colorful = []
    if gerber_path.exists():
        import zipfile
        try:
            with zipfile.ZipFile(gerber_path) as z:
                colorful = [n for n in z.namelist() if "Fabrication_Colorful" in n]
                fcbm = any("BoardOutlineMark" in n for n in colorful)
        except zipfile.BadZipFile:
            pass

    write = res.get("write") if isinstance(res, dict) else None
    result = {
        "ok": bool(isinstance(write, dict) and write.get("image")) and res.get("gerber") is not None,
        "projectName": name,
        "board": res.get("board"),
        "pcbUuid": res.get("pcb"),
        "write": write,
        "gerberBytes": res.get("gerber"),
        "fcbm": fcbm,
        "colorfulFiles": colorful,
        "error": res.get("err"),
        "errs": list(res.get("errs") or []),
        "gerberPath": str(gerber_path) if gerber_path.exists() else "",
    }
    if write and write.get("err"):
        result["errs"].extend(write["err"])
    if fcbm is False:
        log("  注意：本次导出没有 FCBM（Mark 点文件）；下单前请在预览里确认彩印对位")

    # 工程留在 EDA 自己的工程目录（`dmt_Project.getCurrentProjectInfo()` 里能查到位置）。
    # 不做「建完再搬」：编辑器持有该工程的内存状态，复制+删原件会让它指向不存在的路径，
    # 表现就是「打开工程失败」或「打开是空板」。搬移能力等 EDA 提供指定路径的 API 再说。
    try:
        info = _run_invoke(exe, session_id, """
const o={projectDir:null, projectUuid:null, friendlyName:null, err:null};
try {
  const c = await eda.dmt_Project.getCurrentProjectInfo();
  o.projectUuid = c && c.uuid;
  o.friendlyName = c && c.friendlyName;
} catch (e) { o.err = String(e && e.message); }
return o;
""", timeout_s=60)
        result["projectUuid"] = info.get("projectUuid")
        result["projectNameFriendly"] = info.get("friendlyName")
    except SystemExit:
        pass
    base = default_eda_projects_dir()
    if base is not None:
        for cand in (base / name, base / name / name):
            if cand.exists() and cand.is_dir():
                result["projectDir"] = str(cand)
                break

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def _gerber_area_mm2(text: str) -> tuple[float, int]:
    """解析 RS-274X 的 G36/G37 区域，返回 (面积 mm², 区域数)。"""
    mfs = re.search(r"%FSLAX(\d)(\d)Y(\d)(\d)\*%", text)
    scale = 10 ** (int(mfs.group(2)) if mfs else 5)
    polys, cur, on = [], [], False
    for line in text.splitlines():
        t = line.strip()
        if t.startswith("G36"):
            on = True; cur = []; continue
        if t.startswith("G37"):
            on = False
            if len(cur) >= 3:
                polys.append(cur)
            cur = []; continue
        m = re.match(r"^G0?1X(-?\d+)Y(-?\d+)D0[12]\*?$", t)
        if on and m:
            cur.append((int(m.group(1)) / scale, int(m.group(2)) / scale))
    tot = 0.0
    for pl in polys:
        a = 0.0
        for i in range(len(pl)):
            x1, y1 = pl[i]
            x2, y2 = pl[(i + 1) % len(pl)]
            a += x1 * y2 - x2 * y1
        tot += abs(a) / 2
    return tot, len(polys)


def _gerber_bbox(text: str) -> tuple[float, float] | None:
    mfs = re.search(r"%FSLAX(\d)(\d)Y(\d)(\d)\*%", text)
    scale = 10 ** (int(mfs.group(2)) if mfs else 5)
    pts = re.findall(r"X(-?\d+)Y(-?\d+)D0[123]", text)
    if not pts:
        return None
    xs = [int(a) / scale for a, b in pts]
    ys = [int(b) / scale for a, b in pts]
    return (max(xs) - min(xs), max(ys) - min(ys))


def cmd_probe(src: str, out: Path, ink_width_mm: float = 0.0) -> int:
    """量一块现成的彩印板：板面 / 各层面积占比 / 出界幅度 / 沉金占比。

    用途：拿到别人的成品包（或自己导出的包）后，用**独立的解析器**量一遍，
    得到可以直接照抄的数字——不是"看着像"，而是 mm 和百分比。

    借鉴自 YHLLXY_pcb-art-skill 的 07-从参考板抄什么 / 22-area_budget，
    但那两处只是脚本，这里做成子命令，并且不依赖它们的代码。
    """
    import zipfile
    out.mkdir(parents=True, exist_ok=True)
    p = Path(src)
    files: dict[str, str] = {}
    if p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p) as z:
            for n in z.namelist():
                if n.upper().endswith((".GTL", ".GTS", ".GTO", ".GBL", ".GBS", ".GBO",
                                       ".GKO", ".FCBO", ".FCBM")):
                    files[n] = z.read(n).decode("utf-8", "replace")
    elif p.is_dir():
        for f in sorted(p.iterdir()):
            if f.suffix.upper().endswith((".GTL", ".GTS", ".GTO", ".GBL", ".GBS",
                                          ".GBO", ".GKO", ".FCBO", ".FCBM")):
                files[f.name] = f.read_text(encoding="utf-8", errors="replace")
    else:
        raise SystemExit("probe 需要 .zip 或解压后的目录")

    def find(suffix: str):
        for n, t in files.items():
            if n.upper().endswith(suffix):
                return n, t
        return None, None

    gko_name, gko = find(".GKO")
    if gko is None:
        raise SystemExit("找不到 GKO（板框层），无法量板面")
    bb = _gerber_bbox(gko)
    if bb is None:
        raise SystemExit("GKO 里没有坐标")
    w_mm, h_mm = bb
    board_mm2 = w_mm * h_mm

    layers = {}
    for suffix, label in ((".GTL", "顶铜"), (".GTS", "顶开窗"), (".GBL", "底铜"),
                          (".GBS", "底开窗"), (".GTO", "顶丝印"), (".GBO", "底丝印")):
        n, t = find(suffix)
        if t is None:
            continue
        a, k = _gerber_area_mm2(t)
        layers[label] = {
            "file": n,
            "areaMm2": round(a, 1),
            "pctOfBoard": round(a / board_mm2 * 100, 2),
            "regions": k,
        }

    # 出血：某层 bbox 比板框大多少
    bleed = {}
    for suffix, label in ((".GTL", "顶铜"), (".GTO", "顶丝印"), (".GTS", "顶开窗")):
        n, t = find(suffix)
        if t is None:
            continue
        b = _gerber_bbox(t)
        if b is None:
            continue
        bleed[label] = [round(b[0] - w_mm, 2), round(b[1] - h_mm, 2)]

    colorful = sorted(n for n in files if "Fabrication_Colorful" in n)
    gold_pct = layers.get("顶开窗", {}).get("pctOfBoard")

    data = {
        "ok": True,
        "source": str(p),
        "boardMm": [round(w_mm, 2), round(h_mm, 2)],
        "boardAreaMm2": round(board_mm2, 1),
        "layers": layers,
        "bleedMm": bleed,
        "colorfulFiles": colorful,
        "goldPctOfBoard": gold_pct,
        "cracks": [],
    }

    # 口径提醒（把 22-area_budget 踩过的坑直接内建）
    if gold_pct is not None:
        if gold_pct <= 20:
            data["goldCoupon"] = "可走免费沉金券（≤20%）"
        elif gold_pct <= 30:
            data["goldCoupon"] = "超免费券 20%，但有偿沉金未到加价起点 30%"
        else:
            data["goldCoupon"] = "超 30%，超出部分按 5.6 元/%/㎡ 加收"
    # 竖版 vs 横版：板面口径按 bbox，不是按外接方框
    data["cracks"].append(
        "板面积按板框 bbox 计算；若板是异形（菱形/圆），实际面积更小，"
        "沉金占比会被低估——异形板请用 GKO 的 shoelace 面积做分母")

    (out / "probe.json").write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_candidates(src: Path, out: Path, width_mm: float, margin: float) -> int:
    """列出「可能该做沉金」的候选区域，输出 JSON + 编号标注图。

    这是「算法 + AI + 用户」协作的接口：
      算法  → 筛出像金属的像素、聚成区域、量出客观特征、编号
      AI    → 看图 + 读表，回答「第 3、7、12 号是宝石/发饰/纽扣」
      用户  → 最终确认
    下游 pipeline 用 --gold-regions 3,7,12 精确执行，不再靠猜。
    """
    out.mkdir(parents=True, exist_ok=True)
    rgb, alpha = load_source(src)
    box, method = subject_box(rgb, alpha, margin)
    x0, y0, x1, y1 = box
    crop = rgb[y0:y1, x0:x1]
    amap = (np.full(crop.shape[:2], 255, dtype=np.uint8) if alpha is None
            else alpha[y0:y1, x0:x1])
    figure = amap > 127

    # 与 pipeline 相同的缩放尺度（宽度→px），保证编号与最终板一致
    w_px = 40.0 * width_mm
    scale = min(1.0, w_px / crop.shape[1])
    tw, th = max(32, int(round(crop.shape[1] * scale))), max(32, int(round(crop.shape[0] * scale)))
    px_per_mm = tw / width_mm
    rgb_s = np.asarray(Image.fromarray(crop, "RGB").resize((tw, th), Image.LANCZOS))
    fig_s = np.asarray(Image.fromarray(amap, "L").resize((tw, th), Image.LANCZOS)) > 127

    labels, regions = gold_candidates(rgb_s, fig_s, px_per_mm)
    draw_candidates(rgb_s, labels, regions, out / "gold-candidates.png", px_per_mm)

    area_board = float(fig_s.sum())
    for r in regions:
        r["pctOfSubject"] = round(r["areaMm2"] * (px_per_mm ** 2) / max(1.0, area_board) * 100, 2)

    hints = []
    if not regions:
        hints.append("没有找到像金属的区域：这张图可能没有金色/银色配饰，"
                     "建议改用 goldHighlight 方案，或让用户手绘蒙版")
    else:
        top = regions[:5]
        hints.append("按面积从大到小：第 1 大方块通常是背景或大件衣物，别默认选它")
        hints.append("派发规则：面积 0.5–40 mm²、饱和度 >0.45、形态紧凑（fillRatio>0.5）"
                     "的多为宝石/纽扣/发饰；面积 >200 mm² 或 aspect 极端的多为衣物/头发")
        hints.append(f"当前最大 5 块：{[ (r['id'], r['areaMm2'], r['hueDeg']) for r in top ]}")

    data = {
        "ok": True,
        "source": str(src),
        "widthMm": round(width_mm, 2),
        "heightMm": round(tw and th / px_per_mm, 2),
        "pxPerMm": round(px_per_mm, 2),
        "subjectPixels": [tw, th],
        "candidateCount": len(regions),
        "labeledImage": str(out / "gold-candidates.png"),
        "regions": regions,
        "hints": hints,
    }
    (out / "gold-candidates.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in data.items() if k != "regions"}, ensure_ascii=False))
    print(f"候选 {len(regions)} 个，详见 {out / 'gold-candidates.json'}")
    return 0


def cmd_analyze(src: Path, margin: float) -> int:
    rgb, alpha = load_source(src)
    box, method = subject_box(rgb, alpha, margin)
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    info = {
        "ok": True,
        "sourcePixels": [rgb.shape[1], rgb.shape[0]],
        "boardPixels": [w, h],
        "aspect": round(w / h, 4),
        "alpha": alpha is not None,
        "figureMethod": method,
        "pixelsAt66mm": int(66 * 40),
        "note": ("主体宽度够（≥1000 px），66 mm 板会有 ≥30 px/mm" if w >= 1000
                 else "主体宽度不足 1000 px：66 mm 板上会 <15 px/mm，细节发糊"),
    }
    print(json.dumps(info, ensure_ascii=False))
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="jlc_colorful.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("analyze", help="看源图适不适合彩印")
    a.add_argument("src")
    a.add_argument("--margin", type=float, default=DEFAULT_MARGIN)

    pr = sub.add_parser("probe", help="量一块现成彩印板（Gerber zip 或目录）")
    pr.add_argument("src")
    pr.add_argument("out")

    c = sub.add_parser("candidates", help="列出沉金候选区域（供 AI/用户指认）")
    c.add_argument("src")
    c.add_argument("out")
    c.add_argument("--width-mm", type=float, default=55.6)
    c.add_argument("--margin", type=float, default=DEFAULT_MARGIN)

    b = sub.add_parser("pipeline", help="跑彩印流水线")
    b.add_argument("src")
    b.add_argument("out")
    b.add_argument("--width-mm", type=float, default=55.6)
    b.add_argument("--colors", type=int, default=DEFAULT_COLORS)
    b.add_argument("--px-per-mm", type=float, default=DEFAULT_PX_PER_MM)
    b.add_argument("--no-dither", action="store_true")
    b.add_argument("--margin", type=float, default=DEFAULT_MARGIN)
    b.add_argument("--corner-mm", type=float, default=DEFAULT_CORNER_MM)
    b.add_argument("--craft", default=DEFAULT_CRAFT, choices=list(CRAFT_PRESETS),
                   help="彩印工艺方案：" + " / ".join(f"{k}={v['name']}" for k, v in CRAFT_PRESETS.items()))
    b.add_argument("--gold-pct", type=float, default=None,
                   help="覆盖方案的沉金面积百分比（不给就用方案默认）")
    b.add_argument("--gold-regions", default=None,
                   help="按候选编号指定沉金区域，如 3,7,12（配合 candidates 子命令）")
    b.add_argument("--gold-mask-image", default=None,
                   help="外部沉金蒙版图（白=沉金）。给了就完全按蒙版走，不再自动挑位置")
    b.add_argument("--gold-strategy", default=None,
                   choices=["accents", "highlights", "innerFrame", "none"],
                   help="覆盖方案的沉金选区策略")
    b.add_argument("--backplate", default=None,
                   help="卡片底色油墨：auto / #RRGGBB / none；不给就用方案默认")
    b.add_argument("--backplate-inset", type=float, default=None,
                   help=f"卡片底离板边（毫米），默认 {BACKPLATE_DEFAULT_INSET_MM}")
    b.add_argument("--backplate-radius", type=float, default=None,
                   help=f"卡片底圆角（毫米），默认 {BACKPLATE_DEFAULT_RADIUS_MM}")
    b.add_argument("--keyline", default=None,
                   choices=["none", "silhouette", "frame", "both"],
                   help="金色描边：剪影 / 卡片边 / 两者；不给就用方案默认")
    b.add_argument("--keyline-width", type=float, default=None,
                   help=f"金色描边可见宽度（毫米），默认 {KEYLINE_WIDTH_MM}")
    b.add_argument("--no-silk-mark", action="store_true",
                   help="不放假字符占位（默认放：官方规则下能避免客编被印到开窗层）")
    b.add_argument("--side", choices=["top", "both"], default="top")
    b.add_argument("--cutout", default="none",
                   choices=["none", "cornerStars", "moons", "scattered", "custom"],
                   help="镂空方案：none / 四角星 / 顶部弯月 / 散点（当星点）/ custom（配 --cutout-json）")
    b.add_argument("--cutout-json", default=None,
                   help="自定义镂空 JSON（坐标 mm，原点左下）。给了就忽略 --cutout 预设")
    b.add_argument("--hole", action="store_true", help="挂孔（默认不挂：彩印板多为摆件/卡片）")
    b.add_argument("--hole-dia", type=float, default=HOLE_DIAMETER_MM)
    b.add_argument("--offset-x", type=float, default=0.0)
    b.add_argument("--offset-y", type=float, default=0.0)
    b.add_argument("--js", default=None)
    b.add_argument("--png", default=None)

    e = sub.add_parser("eda", help="写入 EDA 并导出带彩印的 Gerber")
    e.add_argument("--session", required=True, help="lceda-pro session id")
    e.add_argument("--dir", required=True, help="项目目录（含 write.js）")
    e.add_argument("--project-name", default="")
    e.add_argument("--keep-in-eda", action="store_true", help=argparse.SUPPRESS)  # 兼容旧调用，恒为不搬
    e.add_argument("--timeout-s", type=int, default=300)

    args = p.parse_args(argv)
    if args.cmd == "analyze":
        return cmd_analyze(Path(args.src), args.margin)
    if args.cmd == "probe":
        return cmd_probe(args.src, Path(args.out))
    if args.cmd == "candidates":
        return cmd_candidates(Path(args.src), Path(args.out), args.width_mm, args.margin)
    if args.cmd == "eda":
        return cmd_eda(args.session, Path(args.dir), args.project_name, args.timeout_s)
    return cmd_pipeline(
        Path(args.src), Path(args.out), args.width_mm, args.colors, args.px_per_mm,
        not args.no_dither, args.hole, args.hole_dia, args.side,
        args.offset_x, args.offset_y,
        Path(args.js) if args.js else None,
        Path(args.png) if args.png else None,
        args.margin, args.corner_mm, args.craft, args.gold_pct, args.gold_strategy,
        Path(args.gold_mask_image) if args.gold_mask_image else None,
        ([int(x) for x in args.gold_regions.split(",") if x.strip()]
         if args.gold_regions else None),
        args.cutout,
        args.backplate, args.backplate_inset, args.backplate_radius,
        args.keyline, args.keyline_width,
        not args.no_silk_mark,
        Path(args.cutout_json) if args.cutout_json else None,
    )


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main(sys.argv[1:]))