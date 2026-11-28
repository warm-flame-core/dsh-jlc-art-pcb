# dsh-jlc-art-pcb

把一张插画变成**可打样的 PCB 艺术板** —— 嘉立创（JLCPCB）打样券驱动的 DeepSeek Harness 插件。

给一张图，产出异形板框、分层几何、EasyEDA 可直接执行的脚本、成品效果图和下单清单。

面向**二次元 / 图案装饰板**，不是功能板（不涉及原理图、BOM、布线、贴片）。

![效果示例](assets/preview.png)

> 左：沉金 ENIG（露铜钳制在 20% 内，能保住免费沉金券）
> 中：OSP 裸铜（无面积限制，可大面积露铜）
> 右：异形板框 + 挂孔

## 安装

```bash
# npm（推荐，预构建，免构建授权）
dsh plugin --profile web add dsh-jlc-art-pcb

# 或直接从 GitHub
dsh plugin --profile web add warm-flame-core/dsh-jlc-art-pcb
```

> `web` 换成你的 profile 名（如 `desktop`）。

## 装什么

| 组件 | 说明 |
|---|---|
| `jlc_validate_constraints` 工具 | 校验设计是否满足嘉立创工艺约束（含彩印强约束组合） |
| `jlc_build_artwork` 工具 | 单色/双色（OSP、沉金）流水线：分色 → 矢量 → EDA 脚本 |
| `jlc_build_colorful` 工具 | **付费彩印板**流水线：位图量化 → 矩形板框 → 写 EDA → 导出彩印 Gerber |
| `jlc-art-pcb` Skill | 分支决策、八阶段门控、分层方法、EDA 陷阱 |

## 三条工艺分支

| | A：OSP 露铜 | B：沉金（2–3 色） | C：付费彩印 |
|---|---|---|---|
| 成本 | **免费**（每月 2 张券） | **免费**（沉金券，金 ≤20%） | 付费（彩印券 30/50 元可抵） |
| 视觉 | 铜色 + 板底色 | 金色 + 白色 + 板底色 | 全彩（UV 打印，1200 dpi） |
| 做法 | 铜/丝印**矢量多边形** | 同左 | 丝印层**位图对象** + 彩印四件套 |
| 适合 | 线稿、剪影、徽记 | 二次元角色、要金色的图案 | 彩色插画、渐变、双面 |
| 硬约束 | — | 金面积 ≤20%、2–4 层、1.6mm | 仅 2/4 层、**白阻焊**、沉金、1oz 铜、1U" 金厚、拼板 V-CUT ≥70mm |

**选错分支整块板要重做**，所以 Skill 强制在 P0 定分支。

## 用法

```
jlc_build_artwork
  sourceImage: F:/我的图/character.png
  workDir:     F:/projects/art-pcb/my-board
  widthMm:     60
  addHole:     true
  maskColor:   black
  finish:      enig
```

产出：

```
my-board/
├── source.png     原始图
├── final.png      成品效果图
├── write.js       写入 EasyEDA 的脚本
├── polys.json     多边形数据
├── spec.json      尺寸与统计
└── out/           分层掩码
```

彩印（付费）走另一个工具，给了 sessionId 就会自动建工程、写图元、导出带彩印四件套的 Gerber：

```
jlc_build_colorful
  sourceImage: F:/我的图/character.png
  workDir:     F:/projects/art-pcb/color-card
  widthMm:     66
  side:        both        # 双面，底面自动镜像
  addHole:     true
  sessionId:   <lceda-pro session list 里的 id>
```

产出：`color-top.png`（送印位图）/ `color-bot.png` / `final.png` / `write.js` /
`spec.json` / `gerber.zip`（含 `Fabrication_Colorful*` 四件套）/ `project/`（EDA 工程）。

单色路线落板仍需手工 invoke：

```bash
lceda-pro open --path <工程路径>
lceda-pro invoke --session <id> --ext-uuid eda --timeout 180000 --code-file write.js
```

## 环境要求

- **DeepSeek Harness** ≥ 0.2.2
- **Python 3.9+** 与 `numpy`、`Pillow`（用于图像处理）
- **嘉立创 EDA 专业版 ≥ 4.1.60 桌面版**（落板用；在线版只能手工粘贴脚本）

Python 找不到时：
- 插件配置 `pythonPath` 指向解释器
- 或环境变量 `JLC_PYTHON`

## 为什么流水线走 Python

图像分色、轮廓追踪、形态学、贝塞尔平滑 —— 用 PIL/numpy 实现简洁可靠。
用 JS 重写等于把 2000 行已验证代码重来一遍，质量更难保证。
代价是用户机器要有 Python。

## 已知限制

- **单色路线仍是单面板**（顶层），背面镜像未实现；**彩印路线支持双面**（底面自动镜像）。
- **彩印板框固定为矩形**（可圆角）。异形剪影板只在单色路线支持，彩印异形属远期规划。
- 彩印的「沉金高光 / 镂空 / 装饰孔」尚未接入，当前只做位图 + 矩形板框 + 挂孔。
- 彩印数据（FCTS/FCBS）是嘉立创私有格式，**只有 EasyEDA Pro 导出的才被接受**，
  所以彩印必须走 EDA；不提供离线自研生成。
- 分色阈值按示例图标定，风格差异大的图需重新调参。
- 不自动下单（嘉立创下单页需人工确认与付款）。

## 致谢

分层方法、细线保护与去毛刺边界部分借鉴自
[pcb-art-keychain-skill](https://github.com/xxhhwtxx/pcb-art-keychain-skill)（作者 Wu tai，经授权）。
自检体系参考 [gift-pcb](https://github.com/YHLLXY/pcb-art-skill)（MIT）。详见 `NOTICE`。

## 许可证

MIT
