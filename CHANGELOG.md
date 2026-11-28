# 更新日志

## 0.2.0-alpha.1 — 彩印分支（alpha，无 UI）

> **这是 alpha 版**：只发 GitHub，不发 npm。UI 与用户流程未做，参数走工具入参。

### 新工具
- `jlc_build_colorful` —— 付费彩印板流水线。位图量化 → 矩形（可圆角）板框 →
  写入 EDA 丝印层位图对象 → 导出带 `Fabrication_Colorful*` 四件套的 Gerber。
  给了 `sessionId` 时一条命令走完全程（建工程 → 建板 → 写图元 → 导出）。

### 彩印搭配的工艺（本次实测通过）
| 工艺 | 参数 | 实现方式 |
|---|---|---|
| 纯彩印 | `--craft clean` | 图案 100% 油墨 |
| 金色配饰 | `--craft goldAccent` | 位图挖透明 + 顶层铺铜 + 开窗 |
| 高光沉金 | `--craft goldHighlight` | 同上，按「比周围亮」选 |
| 内嵌金框 | `--craft goldInnerFrame` | 四条独立矩形，只铺铜+开窗（不挖位图） |
| 镂空 | `--cutout cornerStars/moons/scattered` | 板框层独立闭合回路 |

### 沉金的四种指定方式（精度递增）
- `--craft goldAccent` / `goldHighlight`：算法自动挑
- `--gold-regions 3,7,12`：**AI 看图指认候选编号**（推荐，配 `candidates` 子命令）
- `--gold-mask-image mask.png`：用户手绘蒙版
- `--craft goldInnerFrame`：纯几何

### 新增子命令
- `candidates` —— 把图切成候选色块并编号，产出标注图 + JSON，给 AI/用户指认
- `probe` —— 量一块现成彩印板（板面/各层面积占比/出血/沉金口径），用于抄参考件
- `jlc_verify.py` —— **独立**交付前自检（不调 EDA、不复用生成代码）

### 实测证据（2026-11-28 本机，EDA 4.1.99）
- 42 组（7 图 × 6 组合）全过；沉金占比 2.33–9.62%，位图 6–690 KB
- 端到端 3 图导出：`0 错 / 0 警告 / 10 提示`，FCTS 完备，镂空 4 条回路闭合
- **独立校验器抓出 5 个真 bug**：板框未闭合（首尾差 104mm）、星形越界（板面大 0.67mm）、
  GKO 线宽导致尺寸偏大、环形金框被填成实心、透明区在 EDA 画布显示为黑
- EDA `invoke --code-file` 硬上限 **1 MiB**（CODE_TOO_LARGE），已按此收紧位图预算到 720 KB

### 已知限制
- **无 UI**：所有参数走工具入参，没有设置页与会话级配置
- 彩印板框固定矩形；异形剪影只在线稿路线支持
- 镂空只做了 3 个预设（四角星/弯月/散点），未做异形剪影挖空
- 彩印的 `FCTS/FCBS` 是嘉立创私有格式，只能由 EasyEDA Pro 导出
- 不自动下单

---

## 0.2.0 — 付费彩印（彩色丝印）分支

### 新工具
- `jlc_build_colorful` — 彩印板流水线：位图量化 → 矩形板框 → 写入 EDA 丝印层位图对象 →
  导出带 `Fabrication_Colorful*` 四件套的 Gerber。给了 `sessionId` 时一条命令走完全程
  （建工程 → 建板 → 写图元 → 导出 → 工程搬进工作区 → 重开新 session）。
- `jlc_validate_constraints` 彩印档补齐：金厚 1U"、V-CUT 拼板 ≥70×70mm、
  客编不可控提示、Gerber 微调 0.2mm 容差提示、板厚口径冲突提示。

### 实测依据（2026-11-28 本机，EDA 4.1.99）
- `getGerberFile(name, true)` 一次调用即产出 `FCBM/FCTS/FCBS/FCBO` 四件套；
  无需在 UI 开「使用嘉立创彩色丝印工艺」开关。
- 彩印图案 = 丝印层上的「二进制内嵌对象」（`pcb_PrimitiveObject`），
  不能用 `pcb_PrimitiveImage`（官方明示会归一化缩放）。
- FCTS 体积 ≈ 1.33 × 位图字节（实测：192.6 KB 位图 → 259.0 KB FCTS）。
- 端到端：写 4 类图元 0 失败，导出 115–533 KB zip，四件套齐全，NPTH 钻带正常。

### 流水线能力
- 位图量化到 6–8 色调色板（对齐 UV 6 色），自动降档压到 1.5 MB 以内
- 透明区保留为「不印」（将来接阻焊开窗 = 沉金高光）
- 矩形/圆角板框；双面时底面自动水平镜像
- 主图留白、挂孔、效果图渲染

### 已知限制
- 彩印板框固定矩形（异形只在单色路线）
- 沉金高光 / 镂空 / 装饰孔阵列尚未接入
- 彩印数据只认 EasyEDA Pro 导出，不提供离线自研生成
- 不自动下单

---

## 0.1.0 — 首个可用版本

### 工具
- `jlc_check_environment` — 环境自检：Python / numpy / Pillow / EDA CLI / 窗口连接，
  缺失时给出修复命令与官方链接
- `jlc_audit_canvas` — 画布预检：工程里有几块 PCB、各有多少图元、该新建还是复用
- `jlc_build_artwork` — 一条命令跑完：分色 → 裁板 → 矢量化平滑 → 生成 EDA 脚本 + 效果图
- `jlc_validate_constraints` — 嘉立创工艺约束校验（三档阈值 + 彩印六项强约束）

### 流水线能力
- 异形板框（贴合图形剪影）+ 可选挂孔
- 支持透明底（alpha）与白底两种素材
- 自适应暗色阈值（Otsu），不依赖固定阈值
- 四种造型风格预设：`tritone` / `lineart` / `halftone` / `solid`
- OSP / 沉金两种工艺档案，自动切换面积上限、层数、板厚校验
- 金色占比自动钳制到 ≤20%（保住免费沉金券）
- 轮廓平滑去台阶（短边合并 + Chaikin + DP）
- 成品效果图渲染（按物理材料还原）

### 已知限制
- 仅单面板（顶层）
- 彩色丝印的 Fabrication_Colorful* 文件未实现
- 水彩/厚涂类素材分色效果有限

### 致谢
分层方法与细线保护部分借鉴自 pcb-art-keychain-skill（经作者授权）；
自检体系参考 gift-pcb（MIT）。详见 NOTICE。
