# StockPick v2.3.7

> 从 v2.3.6 升级到 v2.3.7。本次只修一件事：**AI 研判适配推理型大模型**（如 `ling-3.0-flash-fin`）。

## 问题

推理型模型会先输出一大段思考过程，且思考 token 也计入 `max_tokens`。旧版 `llm_ask` 固定 `max_tokens=2000`，会被思考吃光、正文截断（`finish_reason=length`），返回内容变成思维链草稿；程序按 6 段格式正则解析时把草稿里复述的「评分：0-100」误解析成 0 分、与动作冲突，并把自言自语抓进「观察」。

## 修复

* **`max_tokens` 默认 2000 → 4096**（`sb_data.llm_ask`）；新增配置项 `llm_max_tokens`（256–16384，clamp 越界值，非法值回退 4096），可写进 `config.json` 按模型调整。
* **解析器改进**（`sb_ai.parse_result`）：
  * 段落 / 字段出现多个同名标签时取**最后一段**（正式输出在思考草稿之后）；
  * 兼容 `**结论：**`、`### 结论：`、`- 结论：` 等 markdown / 列表前缀写法；
  * 评分解析排除「0-100」模板，取最后一个合法整数。
* 普通模型（DeepSeek / MIMO 等）行为不变，仍走同一 OpenAI 兼容接口。

## 验证

* 回归脚本 `tools/_test_v237.py`：标准 6 段解析、思考草稿混合样本（score 55 / 观望 / 无冲突 / 理由 2 风险 1 观察 1）、只有模板时 score 为空、markdown 变体、`llm_max_tokens` 默认 4096 / 显式 8192 / 非法回退、base 已含 `/chat/completions` 不重复拼接，全部 PASS。
* 真实 API 端到端（蚂蚁数科 MaaS，`https://maas-api.antdigital.com/v1`，`ling-3.0-flash-fin`，新参数 4096）：12.3 秒返回干净 6 段，解析得 评分 55 / 观望 / 无冲突，理由 3 条、风险 2 条、观察 1 条、下次检查「次日 09:15」。

## 升级注意

* 直接解压覆盖旧目录即可，`config.json`、`paper_sessions/`、`alpha158_live.sqlite` 等用户数据不会被动。
* 使用 `ling-3.0-flash-fin` 这类推理模型：无需改配置，默认 4096 即可正常输出；若换更长思考的模型仍被截断，可在 `config.json` 加 `"llm_max_tokens": 8192`。
* 完整包内数据快照为 **2026-12-17** 收盘，并附带年度冻结模型 `alpha158_models_spec.pkl`；lite 包不含数据与模型。
* 旧桌面快捷方式如果指向旧 exe，需要改成新的 `股票智能选股悬浮窗V2.3.7.exe`。

## 下载

* `StockPick-v2.3.7-win64.zip`（140,539,883 B，主程序 + `_internal` + 推理引擎 + 数据快照 + 年度冻结模型）
  * SHA256：`9F1C4CBE60CF7DC11E13D9D7734EC25550739F4369E97BDBCF44B079A02FE261`
* `StockPick-v2.3.7-lite-win64.zip`（26,324,606 B，仅主程序 + `_internal` + assets，覆盖升级用）
  * SHA256：`D5951148D5B3CE9DB8BF327FD58ACF4C9EFD31797AFF71C51214DE001374A551`
* 包内 `SHA256SUMS.txt` 为主程序 exe 的校验值：`7423C777D478C9F55335ECE71CFD061B0E17FE1DFDFB9283478CA57365090E35`

> 历史回测 / 模拟结果不代表未来收益，不构成投资建议。