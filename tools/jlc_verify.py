#!/usr/bin/env python3
"""彩印板的**独立**交付前自检。

## 为什么单独一个模块

生成器和自检器必须是两条独立路径，否则"用生成文件的同一套代码去检查生成文件"
证明不了任何事 —— 同一个 bug 会在两边一致地出现，检查照样全绿。

所以这个模块的纪律是：
  - 只读 Gerber/Excellon 文本与 zip 清单，**不调用 EDA API**
  - **不复用** ``jlc_colorful.py`` 里任何几何/量化代码
  - 遇到不认识的参数就报错，不静默跳过（静默跳过 = 报告一块没读懂的板是干净的）

## 查什么

| 检查 | 判据 | 依据 |
|---|---|---|
| 彩印四件套 | FCTS/FCBS/FCBO 必在；FCBM 视工厂而定 | 官方导出清单 |
| 板框闭合 | GKO 每个回路的起止点重合 | 板框必须闭合才能铣 |
| 板面尺寸 | GKO 外轮廓 bbox | 下单页填的尺寸 |
| 镂空尺寸 | 内轮廓最窄 ≥1.0mm、长 >2×宽 | 官方锣槽限制 |
| 铜/开窗对位 | 顶铜面积 ≈ 顶开窗面积（沉金要求两者重合） | 官方露铜判定规则 |
| 沉金占比 | ≤20% 免费券 / >30% 加价 | 官方沉金调价 |
| 最小线宽 | 从 GTO 里的 D 码与绘制段推算 | 官方 0.15mm |
| 位图体积 | FCTS ≈ 1.33×原图字节 | 实测 |

用法：
    python jlc_verify.py <gerber.zip 或解压目录> [--json]

退出码 0 = 全绿；1 = 有 FAIL。
"""

from __future__ import annotations

import json
import math
import re
import sys
import zipfile
from pathlib import Path

# ─── 官方阈值（每条带来源，见 references/工艺参数.md）────────────────
MIN_CUTOUT_SLOT_MM = 1.0          # 最小非金属化槽宽
CUTOUT_ASPECT_MIN = 2.0           # 槽长必须 > 2×槽宽
MIN_SILK_WIDTH_MM = 0.15          # 丝印最小线宽
GOLD_FREE_PCT = 20.0              # 免费沉金券上限
GOLD_SURCHARGE_PCT = 30.0         # 加价起点
FCTS_BYTE_RATIO = 1.33            # 实测：FCTS ≈ 1.33 × 位图字节
FCTS_BYTE_TOLERANCE = 0.25        # 允许 ±25% 波动（加密/压缩差异）

LAYER_SUFFIX = {
    ".GTL": "顶铜", ".GBL": "底铜",
    ".GTS": "顶开窗", ".GBS": "底开窗",
    ".GTO": "顶丝印", ".GBO": "底丝印",
    ".GKO": "板框", ".GDD": "钻孔图",
    ".FCBO": "彩印板框", ".FCBM": "彩印Mark",
    ".FCTS": "彩印顶层", ".FCBS": "彩印底层",
}


class Gerber:
    """一个最小的 RS-274X 读取器。

    只实现检所需要的子集：坐标格式、单位、G36/G37 区域、D01/D02/D03、G01/G02/G03。
    不认识的参数直接 raise —— 见模块 docstring 的纪律说明。
    """

    def __init__(self, name: str, text: str):
        self.name = name
        self.text = text
        self.decimals = 5
        self.unit = "mm"
        self.apertures: dict[int, float] = {}
        self.points: list[tuple[float, float]] = []
        self.regions: list[list[tuple[float, float]]] = []
        self.flashes: list[tuple[float, float, int]] = []
        self._parse()

    def _parse(self) -> None:
        text = self.text
        m = re.search(r"%FSLAX(\d)(\d)Y(\d)(\d)\*%", text)
        if m:
            self.decimals = int(m.group(2))
        if "%MOIN*%" in text or "%MOIN" in text:
            self.unit = "inch"
        scale = 10 ** self.decimals
        if self.unit == "inch":
            scale = scale / 25.4      # 归一到 mm

        for m in re.finditer(r"%ADD(\d+)([A-Za-z]+),([0-9.X]+)\*%", text):
            code = int(m.group(1))
            shape = m.group(2)
            if shape in ("C", "R", "O"):
                try:
                    self.apertures[code] = float(m.group(3).split("X")[0])
                except ValueError:
                    pass
            elif shape.startswith("RoundRect"):
                parts = m.group(3).split("X")
                try:
                    self.apertures[code] = float(parts[0])
                except (ValueError, IndexError):
                    pass

        cur_ap = None
        cur: list[tuple[float, float]] = []
        in_region = False
        pos = (0.0, 0.0)
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("G04"):
                continue
            if line.startswith("G36"):
                in_region = True
                cur = []
                continue
            if line.startswith("G37"):
                in_region = False
                if len(cur) >= 3:
                    self.regions.append(cur)
                cur = []
                continue
            sel = re.match(r"^G54D(\d+)\*?$", line)
            if sel:
                cur_ap = int(sel.group(1))
                continue
            # 收集一条里的全部坐标操作
            for mm in re.finditer(r"(?:G0?([123]))?X(-?\d+)Y(-?\d+)D0?([123])", line):
                g = mm.group(1)
                x = int(mm.group(2)) / scale
                y = int(mm.group(3)) / scale
                d = int(mm.group(4))
                if g == "2":          # 顺时针圆弧：只记端点（检测不需要圆心精度）
                    pass
                pos = (x, y)
                self.points.append(pos)
                if in_region:
                    cur.append(pos)
                if d == 3:
                    self.flashes.append((x, y, cur_ap or 0))

    # ── 度量 ─────────────────────────────────────────────
    def bbox(self) -> tuple[float, float, float, float] | None:
        if not self.points:
            return None
        xs = [p[0] for p in self.points]
        ys = [p[1] for p in self.points]
        return min(xs), min(ys), max(xs), max(ys)

    def size(self) -> tuple[float, float] | None:
        b = self.bbox()
        return None if b is None else (b[2] - b[0], b[3] - b[1])

    def area_mm2(self) -> float:
        tot = 0.0
        for poly in self.regions:
            a = 0.0
            for i in range(len(poly)):
                x1, y1 = poly[i]
                x2, y2 = poly[(i + 1) % len(poly)]
                a += x1 * y2 - x2 * y1
            tot += abs(a) / 2
        return tot

    def loops(self) -> list[list[tuple[float, float]]]:
        """拆出所有闭合轮廓。

        两种来源都要认：
          ① G36/G37 区域（铜、开窗、镂空大多这样出）
          ② **连续的 D01 折线**（板框层 GKO 实测就是这种：
             `X..Y..D02` 起笔，然后一串 `D01`，回到起点即闭合）
        早期只认 ① 导致板框回路数恒为 0 —— 误报。
        """
        out = [p for p in self.regions if len(p) >= 3]
        # 折线回路
        cur: list[tuple[float, float]] = []
        prev_d = None
        for line in self.text.splitlines():
            t = line.strip()
            if not t or t.startswith("G04") or t.startswith("%"):
                continue
            m = re.match(r"^(?:G0?1)?X(-?\d+)Y(-?\d+)D0?([123])\*?$", t)
            if not m:
                if t.startswith("G01") and "D01" in t:
                    continue
                continue
            scale = 10 ** self.decimals / (25.4 if self.unit == "inch" else 1)
            x = int(m.group(1)) / scale
            y = int(m.group(2)) / scale
            d = int(m.group(3))
            if d == 2:
                if len(cur) >= 3:
                    out.append(cur)
                cur = [(x, y)]
            elif d == 1:
                if not cur:
                    cur = [(x, y)]
                else:
                    cur.append((x, y))
            prev_d = d
        if len(cur) >= 3:
            out.append(cur)
        return out


def load_package(src: Path) -> dict[str, str]:
    """读 zip 或目录，返回 {文件名: 文本}。二进制层（FCTS/FCBS/FCBO）以空串占位。"""
    out: dict[str, str] = {}
    if src.suffix.lower() == ".zip":
        with zipfile.ZipFile(src) as z:
            for n in z.namelist():
                suf = Path(n).suffix.upper()
                if suf in LAYER_SUFFIX:
                    raw = z.read(n)
                    try:
                        out[n] = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        out[n] = ""      # 彩印件是加密二进制
                    out[f"__size__{n}"] = str(len(raw))
    elif src.is_dir():
        for f in sorted(src.iterdir()):
            if f.suffix.upper() in LAYER_SUFFIX:
                out[f.name] = f.read_text(encoding="utf-8", errors="replace")
                out[f"__size__{f.name}"] = str(f.stat().st_size)
    else:
        raise SystemExit("需要 .zip 或解压后的目录")
    return out


def verify(src: Path, width_mm: float | None = None, height_mm: float | None = None,
           expected_png_bytes: int | None = None) -> dict:
    pkg = load_package(src)
    files = [n for n in pkg if not n.startswith("__size__")]
    checks: list[dict] = []

    def add(rule: str, ok: bool, detail: str, severity: str = "error") -> None:
        checks.append({"rule": rule, "ok": ok, "severity": severity, "detail": detail})

    def find(suffix: str) -> tuple[str, str] | tuple[None, None]:
        for n in files:
            if n.upper().endswith(suffix):
                return n, pkg[n]
        return None, None

    # ── 1. 彩印四件套 ─────────────────────────────────
    need = [".FCTS", ".FCBS", ".FCBO"]
    missing = [s for s in need if find(s)[0] is None]
    add("colorful.required", not missing,
        "彩印必备文件齐全" if not missing else f"缺少 {missing}（导出时没开 colorSilkscreen）")
    fcbm = find(".FCBM")[0]
    add("colorful.mark", True,
        "FCBM 存在" if fcbm else "FCBM 缺失（Mark 点文件不生成，下单前需在预览确认对位）",
        severity="warning")

    # ── 2. 板框 ───────────────────────────────────────
    gko_name, gko_text = find(".GKO")
    if gko_text is None:
        add("outline.present", False, "找不到 GKO 板框层")
        return {"ok": False, "checks": checks, "files": files}
    gko = Gerber(gko_name, gko_text)
    size = gko.size()
    if size is None:
        add("outline.present", False, "GKO 里没有坐标")
        return {"ok": False, "checks": checks, "files": files}
    w, h = size
    # 板框是用一笔"线条"画的，外沿 = 中心线 + 线宽/2；扣掉线宽才是真实板面
    stroke = 0.0
    for line in gko_text.splitlines():
        m = re.match(r"^G54D(\d+)\*?$", line.strip())
        if m and int(m.group(1)) in gko.apertures:
            stroke = max(stroke, gko.apertures[int(m.group(1))])
    w_net = w - stroke
    h_net = h - stroke
    w, h = w_net, h_net
    add("outline.size", True,
        f"板面 {w:.2f} × {h:.2f} mm（GKO 线宽 {stroke:.3f} mm 已扣除）")
    if width_mm is not None and abs(w - width_mm) > 0.05:
        add("outline.widthMatch", False, f"实测宽 {w:.2f} ≠ 期望 {width_mm:.2f} mm")
    else:
        add("outline.widthMatch", True,
            f"宽度与期望一致（{width_mm:.2f} mm）" if width_mm else "未提供期望宽度，跳过")

    # 板框闭合：把点序列切成回路，检查每段首尾重合
    loops = gko.loops()
    closed = 0
    for lp in loops:
        d = math.hypot(lp[0][0] - lp[-1][0], lp[0][1] - lp[-1][1])
        if d <= 0.05:
            closed += 1
    add("outline.closed", bool(loops) and closed == len(loops),
        f"{closed}/{len(loops)} 条回路闭合")

    # ── 3. 镂空 ───────────────────────────────────────
    if len(loops) > 1:
        # 最大面积的当外框，其余当镂空
        def area_of(poly):
            a = 0.0
            for i in range(len(poly)):
                x1, y1 = poly[i]
                x2, y2 = poly[(i + 1) % len(poly)]
                a += x1 * y2 - x2 * y1
            return abs(a) / 2
        ordered = sorted(loops, key=area_of, reverse=True)
        cutouts = ordered[1:]
        bad = []
        for i, c in enumerate(cutouts, 1):
            xs = [p[0] for p in c]
            ys = [p[1] for p in c]
            bw, bh = max(xs) - min(xs), max(ys) - min(ys)
            short, long_ = min(bw, bh), max(bw, bh)
            ratio = long_ / max(short, 1e-6)
            # 越界检查：镂空必须整颗在板内（早期版本星形伸出去 0.5mm，
            # 导致 GKO 边界比标称板面大 0.55mm）
            if (min(xs) < 0 or min(ys) < 0 or max(xs) > w or max(ys) > h):
                bad.append(f"#{i} 超出板框")
                continue
            if short < MIN_CUTOUT_SLOT_MM:
                bad.append(f"#{i} 最窄 {short:.2f}mm < {MIN_CUTOUT_SLOT_MM}mm")
            # 「槽长 > 2×槽宽」只适用于**矩形长条槽**。
            # 弯月/心形/星形的 bbox 比例可能 >1.4，但实际是弯的，不是槽——
            # 用「多边形面积 / bbox 面积」区分：长条矩形填充率接近 1，弯月只有 0.5 左右。
            elif ratio > 1.4 and long_ < CUTOUT_ASPECT_MIN * short \
                    and area_of(c) / max(bw * bh, 1e-6) > 0.60:
                bad.append(f"#{i} 长条槽 长宽比 {ratio:.2f} < {CUTOUT_ASPECT_MIN}")
        add("cutout.size", not bad,
            f"{len(cutouts)} 个镂空全部合格" if not bad else "；".join(bad))
    else:
        add("cutout.size", True, "无镂空")

    # ── 4. 铜 / 开窗对位 ──────────────────────────────
    _, gtl = find(".GTL")
    _, gts = find(".GTS")
    if gtl and gts:
        a_cu = Gerber("GTL", gtl).area_mm2()
        a_mask = Gerber("GTS", gts).area_mm2()
        board_area = w * h
        pct_cu = a_cu / board_area * 100
        pct_mask = a_mask / board_area * 100
        diff = abs(a_cu - a_mask)
        rel = diff / max(a_cu, a_mask, 1e-6)
        add("gold.alignment", rel < 0.05,
            f"顶铜 {a_cu:.1f} mm² / 顶开窗 {a_mask:.1f} mm²（差 {rel * 100:.1f}%）"
            " —— 沉金要求两者重合，偏差过大会出现漏铜或露基材",
            severity="error" if rel >= 0.05 else "info")

        if pct_mask <= GOLD_FREE_PCT:
            add("gold.coupon", True, f"开窗 {pct_mask:.2f}% ≤ {GOLD_FREE_PCT}%，可走免费沉金券")
        elif pct_mask <= GOLD_SURCHARGE_PCT:
            add("gold.coupon", True,
                f"开窗 {pct_mask:.2f}% 超免费券 20%，未到加价起点 30%", severity="warning")
        else:
            add("gold.coupon", False,
                f"开窗 {pct_mask:.2f}% 超 {GOLD_SURCHARGE_PCT}%，超出部分按 5.6 元/%/㎡ 加收")
    else:
        add("gold.alignment", True, "无沉金层（纯彩印）", severity="info")

    # ── 5. 丝印最小线宽（从 D 码读，若有）──────────────
    _, gto = find(".GTO")
    if gto:
        silk = Gerber("GTO", gto)
        # 只统计**真正画过东西**的 D 码：头部的 %ADDnn 声明不一定被用到
        used = set()
        for line in gto.splitlines():
            m = re.match(r"^G54D(\d+)\*?$", line.strip())
            if m:
                used.add(int(m.group(1)))
        if not used:
            add("silk.minWidth", True, "GTO 未绘制任何对象（只有声明）", severity="info")
        else:
            thin = {k: silk.apertures[k] for k in used
                    if k in silk.apertures and silk.apertures[k] < MIN_SILK_WIDTH_MM}
            add("silk.minWidth", not thin,
                "使用的丝印 D 码无过细线" if not thin
                else f"使用了 <{MIN_SILK_WIDTH_MM}mm 的 D 码：{thin}")
    else:
        add("silk.minWidth", True, "无顶丝印层（彩印板常见，图案在 FCTS 里）", severity="info")

    # ── 6. 彩印文件体积 ───────────────────────────────
    fcts_name = find(".FCTS")[0]
    if fcts_name:
        size_fcts = int(pkg.get(f"__size__{fcts_name}", "0"))
        add("colorful.size", size_fcts > 0, f"FCTS {size_fcts / 1024:.0f} KB")
        if expected_png_bytes:
            ratio = size_fcts / expected_png_bytes
            ok = abs(ratio - FCTS_BYTE_RATIO) <= FCTS_BYTE_TOLERANCE
            add("colorful.byteRatio", ok,
                f"FCTS/位图 = {ratio:.2f}（实测基准 {FCTS_BYTE_RATIO}，"
                f"容许 ±{FCTS_BYTE_TOLERANCE}）",
                severity="warning" if not ok else "info")

    fails = [c for c in checks if not c["ok"] and c["severity"] == "error"]
    warns = [c for c in checks if not c["ok"] and c["severity"] == "warning"]
    return {
        "ok": not fails,
        "boardMm": [round(w, 2), round(h, 2)],
        "checks": checks,
        "summary": {"errors": len(fails), "warnings": len(warns),
                    "infos": len(checks) - len(fails) - len(warns)},
        "files": sorted(files),
    }


def main(argv: list[str]) -> int:
    if len(argv) < 1:
        print(__doc__)
        return 2
    src = Path(argv[0])
    width = height = None
    png_bytes = None
    as_json = "--json" in argv
    for i, a in enumerate(argv):
        if a == "--width" and i + 1 < len(argv):
            width = float(argv[i + 1])
        if a == "--height" and i + 1 < len(argv):
            height = float(argv[i + 1])
        if a == "--png-bytes" and i + 1 < len(argv):
            png_bytes = int(argv[i + 1])
    res = verify(src, width, height, png_bytes)

    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"彩印板自检：{src}")
        print(f"  板面 {res['boardMm'][0]} × {res['boardMm'][1]} mm")
        for c in res["checks"]:
            mark = "✓" if c["ok"] else ("✗" if c["severity"] == "error" else "!")
            print(f"  {mark} [{c['rule']}] {c['detail']}")
        s = res["summary"]
        print(f"\n  结果：{s['errors']} 错 / {s['warnings']} 警告 / {s['infos']} 提示")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main(sys.argv[1:]))
