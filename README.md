<div align="center">

# 股票智能选股悬浮窗 · StockPick

**一条 1 行高的悬浮条，把盯盘、选股、AI 研判和模拟交易全塞进去**

不注册账号 · 不装客户端 · 不占半块屏幕 —— 双击 exe，2 秒开始看盘

[![Release](https://img.shields.io/badge/release-v2.3.7-blue)](https://github.com/gdy4803-maker/stock-bar/releases/latest)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6)](https://github.com/gdy4803-maker/stock-bar/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Stars](https://img.shields.io/github/stars/gdy4803-maker/stock-bar?style=social)](https://github.com/gdy4803-maker/stock-bar)

**[⬇️ 下载最新版](https://github.com/gdy4803-maker/stock-bar/releases/latest)** &nbsp;·&nbsp;
[更新日志](CHANGELOG.md) &nbsp;·&nbsp;
[使用帮助](#-常见问题) &nbsp;·&nbsp;
[问题反馈](https://github.com/gdy4803-maker/stock-bar/issues)

<sub>Windows 10/11 · 免安装绿色版 · 纯 Python 标准库 · 完全免费 · 数据只留在本地</sub>

<img src="screenshots/hero.png" width="100%" alt="StockPick：悬浮条 + 个股详情窗（K 线、买卖点 B/S/T、五档盘口、板块标签）">

</div>

---

## ⚡ 30 秒上手

1. 到 [Releases](https://github.com/gdy4803-maker/stock-bar/releases/latest) 下 `StockPick-v2.3.7-win64.zip`，解压到任意目录
2. 双击 `股票智能选股悬浮窗V2.3.7.exe` —— 悬浮条出现在屏幕上，已经在显示行情
3. 右键悬浮条 → **管理自选股**，把你关心的股票/ETF 丢进去；按 `Ctrl + Shift + S` 调外观和刷新频率

> 整个文件夹就是程序本体，拷到 U 盘也能跑。移动时**连文件夹一起搬**，`_internal` 是运行时依赖。

---

## 🎯 它解决什么问题

**盯盘不占屏**：桌面空间被行情软件吃掉一半？它只有一行文字那么高，可以贴在任务栏上、可以设成全透明只留数字，鼠标划过去才展开详情卡（分时 / 持仓 / 竞价评分）。

**选股不做无用功**：全市场 5000 只翻不过来。它先按板块标签收敛范围，再在标签内做「规则初筛 + 大模型复核」，最后给出 3–6 只值得看的候选，点 `+` 直接进自选。

**判断有人复核一遍**：AI 研判不是丢一句"看多"，而是把技术指标（MACD/KDJ/RSI/布林）、基本面、RPS 相对强度、历史统计一起过一遍，给出结论、理由、风险和观察计划 —— 你自己拍板。

**交易先在上面练**：内置模拟盘，买卖按真实费率（佣金 / 最低佣金 / 印花税 / 过户费）记账，持仓、成本、浮盈、已实现一眼清楚；错了可以删掉重来，不用真金白银交学费。

| | StockPick | 传统行情软件 |
|---|---|---|
| 占屏 | 一行文字，可贴任务栏、可全透明 | 半块屏幕起步 |
| 启动 | 双击 exe，2 秒 | 安装、登录、开屏广告 |
| 内存 | < 100 MB | 数百 MB |
| 选股 | 板块标签内 AI 初筛 + 模型复核，点 `+` 进自选 | 全市场列表手工翻 |
| 账号 | 不需要，数据只在本地 | 账号体系 + 行为采集 |

---

## ✨ 功能一览

| 模块 | 能干什么 |
|---|---|
| 🩵 **悬浮行情条** | 胶囊/紧凑双形态、深/浅色、字号 10–16、背景 0% 纯文字；拖动、嵌任务栏、记住位置；点个股切股票、点持仓切金额/涨幅 |
| 📊 **详情卡片** | 悬停即看：分时图（A 股 9:30–15:00、港股 9:30–16:00、美股折北京时间 22:30–05:00）、买卖一报价、盘口、持仓与今日盈亏；`1/2/3` 切个股 / 持仓总览 / 竞价评分 |
| 🔥 **集合竞价** | 9:15–9:25 实时撮合价曲线 + 买卖压力柱 + 5 项可解释评分；AI 研判处二次判断；评分权重每天自动训练 |
| 🎯 **选股工具** | 收盘选股 7 大策略（海龟突破 / RPS 突破 / 放量突破 / 高窄旗形 / 涨停洗盘 / 跌停反包 / 强势回调）、自选强弱排序、全市场异动扫描 |
| 📈 **个股详情窗** | 分时 / 5 日 / 日周月 K 线（MA、MACD、KDJ、量）、十档盘口、涨跌停价、支撑压力、板块概念标签；**可直接买入/卖出**，成交打在 K 线上成 B/S/T 标记 |
| 💼 **模拟盘** | 手工账本（持仓设置）+ 四套独立算法账本（Alpha158 低波5 / 算法 A 狙击 / DUAL-1 双动量 / Alpha158 十只等权），各自现金持仓互不影响 |
| 🧬 **Alpha158-LGBM** | 全主板 3,487 只、966 万根日线、73 因子，7 块 walk-forward LightGBM；每日 16:00 自动更新数据并出 picks，次日开盘按计划执行 |
| ⚖️ **十只等权** | 年度冻结模型（2018–2026）每日 16:00 选前 40 候选，次日开盘 10 只等权（单笔 = 本金 ÷ 10，翻倍后用利润复利）、5 个交易日轮动；等权指数 > MA20 门控 + 年内 −8% 熔断 + 低于 2 元低价股过滤 |
| 🌏 **A 股 / 港股 / 美股 / ETF** | 同一套界面看四个市场，美股盘前盘后只给汇总价（数据源限制） |

---

## 🆕 最近更新

**v2.3.7（当前）** — AI 研判适配推理型大模型（如 `ling-3.0-flash-fin`）：`max_tokens` 默认提到 4096（新增 `llm_max_tokens` 可调），并修掉模型先输出思考草稿时被截断、把「评分：0-100」模板误当 0 分、观察项混入思考自言自语的问题。

**v2.2.1 → v2.3.7 逐版变化**

- **v2.3.7**：AI 研判适配推理型模型——`llm_ask` 的 `max_tokens` 默认 2000 → 4096，新增配置项 `llm_max_tokens`（256–16384）；解析取最后一段、兼容 markdown 加粗写法、评分排除「0-100」模板

- **v2.3.6**：十只等权低价股过滤（开盘价 < 2 元不买，配置项 `min_price` 可调，0 关闭）
- **v2.3.5**：账本 / 配置改为原地覆盖保存（不再把旧文件刷进回收站），多算法窗口刷新落盘限频 15 秒
- **v2.3.4**：十只等权：库断更 / 信号日不是上一交易日禁止开仓，只认年度模型 picks，净值同日去重，3 万本金档 w 固定 1
- **v2.3.3**：K 线左栏自适应宽度、窄窗口自动收起五档盘口；十字光标数据回填顶部八格；左键固定 / 右键取消；Ctrl+滚轮缩放；柱心与横轴刻度对齐
- **v2.3.2**：K 线涨跌幅与蜡烛 / 量柱红绿改为「较昨收」口径
- **v2.3.1**：十只等权门控关闭时仓位系数归零，状态显示与执行一致
- **v2.3.0**：新增「Alpha158 十只等权」会话（年度冻结模型 2018–2026、前 10 等权、5 交易日轮动、门控 + 熔断、单笔 = 本金 ÷ 10、手续费跟随设置页、开盘价成交）

**v2.2.1** — 个股详细窗可以直接买卖（同一本账、同花顺式价格弹窗）、K 线买卖点 B/S 与做 T 标记、Shift+滚轮左右平移；修掉日/周/月 K 线偶发加载不出来（接口单域名间歇 501，改三域名重试 + 本地兜底）。

> 完整记录见 [CHANGELOG.md](CHANGELOG.md) 或 [Releases](https://github.com/gdy4803-maker/stock-bar/releases)。

---

## 📸 界面截图

> 演示数据均为虚构或模拟盘，不含真实资金、账户与密钥。

### 🎈 悬浮条：三种形态，透明度随意拉

<img src="screenshots/preview_bar_styles.png" width="100%" alt="悬浮条三种形态：胶囊默认背景 / 紧凑只留数字 / 纯文字背景0%">

> 停在屏幕最上层，鼠标不点它就不抢焦点。透明度拉到 0% 只剩文字，压在 K 线图、网页或行情软件上都看得清。

### 📈 详细窗口：K 线 + 买卖点 + 直接下单

<img src="screenshots/preview_detail.png" width="100%" alt="详细窗口：日K、MA、B/S/T 买卖点、五档、逐笔、本股交易">

<img src="screenshots/preview_points.png" width="100%" alt="狙击点位：理想买入 / 二次买入 / 止损 / 止盈，每条都有依据和距离">

<img src="screenshots/preview_trade.png" width="100%" alt="同花顺式下单卡：价格/数量步进、买一卖一快捷键、金额费用合计扣款">

> 点「买入 / 卖出」弹出价格卡，成交立刻写进「本股交易」，同时在 K 线上打出 B / S / T 标记；同一天既买又卖记一个 T（做 T 次数）。

### 🤖 AI 研判：评分 + 理由 + 风险 + 观察计划

<img src="screenshots/preview_ai.png" width="100%" alt="AI 研判面板：评分 52/100、动作观望、理由、风险、观察计划、数据质量">

> 接自己的大模型 Key，输出结构化结论；程序再做一层规则复核，评分与动作对不上会直接标红提醒。

### 🎯 选股：Alpha158 因子模型 / 三套算法账本

| Alpha158 选股（73 因子模型分排序） | 多算法模拟盘（各自独立账本） |
|---|---|
| ![Alpha158](screenshots/preview_alpha158.png) | ![多算法](screenshots/preview_multi.png) |

> 左图按模型分给出候选、计划买入价与止损；右图 Alpha158 / 算法 A / DUAL-1 各跑各的现金、持仓和股票池，互相不干扰。

### ⚙️ 设置页

<img src="screenshots/preview_settings.png" width="100%" alt="设置页：外观/透明度/字体、刷新间隔、手续费、AI、快捷键">

---

## ❓ 常见问题

| 问题 | 解决 |
|---|---|
| 双击没反应 / 闪退 | 打开命令行运行 `股票智能选股悬浮窗V2.3.7.exe` 看报错；或先装 VC++ 运行库 |
| 行情不刷新 | 检查网络或改「刷新间隔」；收盘后是静态行情，属正常 |
| 透明度调太低按钮难点 | Windows 半透明窗口的特性，调回 90% 以上或换浅色主题 |
| 高分屏字发虚 | 设置里开 DPI 感知（v1.2.9+ 默认开启） |
| K 线显示"获取失败" | 数据接口临时抽风，双击图表立即重试；程序也会在 60 秒后自动重试，并用本地日线兜底 |
| 数据存在哪 | 全部在程序目录：`config.json`、`auction_data\`、`stock_bar.log`，不上传任何服务器 |

按 `F1` 可打开内置使用帮助（三步上手 / 右键菜单逐项解释 / 快捷键 / 名词解释）。

---

## 🔒 关于数据与隐私

- **无账号、无行为采集**：程序不认识你是谁，只认识你填的股票代码
- **AI Key 可走环境变量** `STOCKPICK_LLM_KEY`，不写进任何文件
- **发布包内置演示配置**，不含任何真实密钥或持仓
- 行情来自公开接口（腾讯 / 新浪 / 东方财富），准确性与及时性以交易所为准

---

## 🛠 技术细节

<details>
<summary><b>架构与容灾设计（点开）</b></summary>

- **纯 Python 标准库**（3.10+ / tkinter），零第三方依赖，打包体积可控
- **三源行情容灾**：腾讯 + 新浪实时合并 → 东方财富兜底，单源失效不断流
- **板块成分容灾**：东财 `clist` 被 WAF 断连时自动切 `push2test` 只读兜底，顺序翻页 + 单页重试
- **K 线多域名重试**：`ifzq` → `proxy.finance.qq.com` → `web.ifzq`，记住上次成功的域名
- **异步取数线程 + 看门狗**：网络抖动自动恢复，退避重试
- **全自绘 UI**：圆角按钮、开关、滑杆、分段器、菜单、表格全部 Canvas 渲染，跟随 DPI 缩放
- **拖动不卡**：拖动期冻结布局，停手 0.12 秒内一次排完（各窗口每步 23–54ms）

</details>

<details>
<summary><b>源码结构（点开）</b></summary>

| 文件 | 职责 |
|---|---|
| `stock_bar.py` | 主程序：行情条渲染、轮询、快捷键、更新 |
| `sb_data.py` | 数据层：腾讯/新浪/东财行情、K 线、评分、选股策略 |
| `sb_ui.py` | 界面：详情卡、设置、自选管理、持仓设置、多算法窗口 |
| `sb_detail.py` | 个股/指数详情窗：分时/5日/K线、买卖面板、B/S/T 标记 |
| `sb_ai.py` | AI 研判：提示词、输出校验、结论对齐 |
| `sb_sector.py` / `sb_pick.py` | 板块标签与成分、标签内选股 |
| `sb_levels.py` | 狙击点位（支撑/压力/止盈止损） |
| `sb_alpha158.py` / `alpha158_*.py` | Alpha158 因子、训练、推理、每日任务 |
| `sb_multi.py` / `sb_paper.py` / `sb_dual.py` | 多算法账本、模拟盘引擎 |
| `sb_spec.py` | 十只等权策略：等权指数 / MA20 门控、数据新鲜度、交易日计数、单笔预算 |
| `sb_theme.py` / `sb_widgets.py` | 主题字体 DPI、自绘控件库 |

从源码跑：

```bash
python stock_bar.py            # 启动
python stock_bar.py --check    # 抓 38 只行情自检
python stock_bar.py --version
```

</details>

<details>
<summary><b>配置项 config.json（点开）</b></summary>

配置保存在程序同目录，升级不丢，可整个拷到别的机器。

| 字段 | 说明 |
|---|---|
| `stocks` | 自选股（自动识别 `sh/sz/bj/hk/us` 前缀） |
| `index` | 右侧指数，如 `sh000001` / `sz399001` / `sh000300` |
| `interval_seconds` | 刷新间隔 0.5–10 秒 |
| `opacity` / `bg_opacity` / `card_opacity` | 文字 / 背景 / 卡片透明度 |
| `theme` / `font_size` / `appearance` | 主题、字号、胶囊或紧凑 |
| `cn_colors` / `fetch_mode` | 红涨绿跌或绿涨红跌；交易时段或全天 |
| `holdings` / `fees` | 模拟盘成交记录与费率 |
| `llm_*` | AI 服务商、接口、模型、Key |

代码格式：`60/68/5` 沪、`00/30/1` 深、`4/8/9` 北、`hk` + 5 位港股、`us` + 代码美股；美股也可直接输入 `QQQ`、`AAPL`、`BRK.B`。

</details>

<details>
<summary><b>仓库结构（点开）</b></summary>

| 路径 | 说明 |
|---|---|
| 根目录 `stock_bar.py` `sb_*.py` `alpha158_*.py` | 全部源码，**平铺导入**（互相 import，不要挪进子目录） |
| `config.example.json` | 配置示例，复制为 `config.json` 后按需修改 |
| `启动股票智能选股悬浮窗.bat` | 源码运行的启动脚本 |
| `股票智能选股悬浮窗.spec` | PyInstaller 打包配置 |
| `assets/` | 内嵌资源源图（logo 等） |
| `docs/` | 发布文案（release-notes） |
| `screenshots/` | README 截图 |
| `LICENSE` `README.md` `CHANGELOG.md` | 协议与文档 |

> 运行时生成的 `config.json`、`auction_data/`、`paper_sessions/`、`alpha158_live.sqlite` 等**不在仓库内**，随程序目录产生，各自保管、不上传。
>
> 策略模型文件（`alpha158_models.pkl`、`alpha158_models_spec.pkl`）不随仓库提供，放到程序目录即可；缺失时自动跳过对应选股。

</details>

<details>
<summary><b>快捷键（点开）</b></summary>

| 快捷键 | 功能 |
|---|---|
| 悬停 | 详情卡（分时 / 持仓 / 竞价评分） |
| 左键 / `→` `←` | 切换自选 |
| `1` `2` `3` | 卡片切个股 / 持仓总览 / 竞价评分 |
| `T` | 评分卡 + 触发 AI 研判 |
| 右键 | 打开菜单 |
| `Ctrl + Shift + S` | 设置 |
| `Ctrl + M` / `Ctrl + H` | 管理自选股 / 持仓设置 |
| `Ctrl + Shift + M` | 多算法模拟盘 |
| `Ctrl + Shift + P` / `D` | 多算法窗口并选中算法 A / DUAL-1 |
| `Ctrl + Shift + A` | Alpha158 选股窗口 |
| `Ctrl + C` | 复制当前行情 |
| `F1` / `F5` / `Esc` | 使用帮助 / 重载配置 / 关闭 |

</details>

<details>
<summary><b>设置一览（点开）</b></summary>

右键 → **设置…**（`Ctrl + Shift + S`），改动即时生效、自动保存。

| 分类 | 可调项 |
|---|---|
| 外观 | 胶囊/紧凑、深色/浅色、字号、显示名称、文字/背景/卡片透明度 |
| 窗口 | 置顶、嵌入任务栏、开机启动、窗口不透明度 40%–100% |
| 行情 | 刷新间隔、请求时段、右侧指数、涨跌配色、持仓显示、详情卡模式 |
| AI 研判 | 服务商（DeepSeek / MIMO / 自定义）、接口、模型、Key |
| 交易手续费 | 股票佣金 / ETF 佣金 / 卖出印花税 |

</details>

<details>
<summary><b>打包与发布（点开）</b></summary>

- 用仓库根目录的 `股票智能选股悬浮窗.spec` 打包：`pyinstaller --noconfirm --clean 股票智能选股悬浮窗.spec`
- 完整包 = `_internal` + 主程序 + `assets` + `alpha158_engine` + 数据快照 + README/CHANGELOG + `SHA256SUMS.txt`
- lite 包只含 `_internal` + 主程序，首次运行自行拉数据

</details>

---

## 📄 声明

[MIT License](LICENSE) · 仅供学习研究，**不构成任何投资建议**。历史回测与模拟收益不代表未来表现，据此操作风险自负。

<div align="center">

**如果它帮你省了一点时间，点个 ⭐ Star 就是最好的支持**

</div>
