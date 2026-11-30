# 小宇宙播客 AI 修复规则

用于基于 `raw/*.speaker.md`、`raw/*.segments.jsonl` 与 `raw/*.meta.json`（含 shownotes）生成顶层最终稿 `<YYYY-MM-DD>-<slug>.md`。脚本负责抓取、下载、双轨 ASR 对齐与格式化；说话人实名映射、切换边界修整、专有名词订正和待确认分级由 AI 按本规则完成。

## 基本边界

- **保留原话风格**：对谈语气、个人表达、案例细节和观点顺序必须保留，不要改写成讲义或摘要体。
- **原始底稿不动**：`raw/*.asr.json` 和 `raw/*.diarization.json` 是原始证据，永不手工修改。
- **先听原声切片再放待确认**：凡是英文产品名、模型版本号或明显音译失真词，先用脚本 `--clip-from-jsonl` / `--clip-spec` 切出 15–35 秒原声 MP3，直接听原声并联网核实官网拼写；只有原声确实听不清或被后期消音（标注 `[消音]`）时才保留原貌或写入 `## 待确认`。
- **可直接修的项**：明显 ASR 同音错字、口语重复字、英文专有名词大小写与拼写、明显断句错误。
- **禁止硬猜的项**：数字、金额、百分比、估值、未在 shownotes 出现的冷门人名/产品名/网址，听原声仍无法确认时保留原句并写入 `## 待确认`。
- **时间戳必须来自真源**：待确认条目和章节标注的时间戳从 `raw/*.segments.jsonl` 的 `start_seconds` 读取。
- **正文保持干净**：最终可读稿里只出现正确写法，不夹杂「ASR 原作 XXX」之类的过程注释。

## 说话人映射与边界核查

1. 结合 `raw/*.meta.json` 中的 `podcast_title`、`podcast_author`、`shownotes` 与 `raw/*.speaker.md` 前 20 段自我介绍，确认 `说话人 0`、`说话人 1` 等分别对应谁。
2. 确认后用脚本重渲染（`--from-raw <meta.json> --speaker-map "0=主持人,1=嘉宾"`）同步 `segments.jsonl`、`segments.vtt`、`speaker.md`。
3. **必查所有说话人切换边界**：声纹分离在快节奏对话中偶有 0.5–2 秒滞后，会把上一位发言人最后半句粘到下一位开头（如引号跨段断裂、反问尾句落到回答者开头），或把下一位开头的应和粘到上一位结尾。AI 修复时必须逐一扫描每个 `### 说话人` 切换点的上段尾句与本段首句，把明显粘连的半句归回正确说话人；拿不准的用 `--clip-spec` 听 10 秒原声确认。

## AI / 创业 / 出海常见术语规范

- `PMF`、`ARR`、`MRR`、`ROI`、`LTV`、`CAC`、`MVP`、`API`、`SaaS`、`SEO`、`SEM`、`B2B`、`B2C`
- `Anthropic`、`Claude`、`Claude Code`、`Opus`、`Sonnet`、`Codex`、`OpenAI`、`GPT`、`GPT Image 2.5`、`Gemini`、`DeepSeek`、`MiniMax`、`Seedance`、`Veo 3`
- `Cursor`、`OpenCode`、`OpenClaw`、`Manus`、`WorkBuddy`、`Muse`、`Vibe Coding`
- `Raphael AI`、`Citely`、`Liblib`、`YouMind`、`BioRender`、`SciSpace`、`DataForSEO`、`OpenSEO`、`Similarweb`、`Semrush`、`Ahrefs`、`TrustMRR`、`OpenRouter`
- `Token`、`1M / 10M 美金`（避免误录为 1兆/10兆美金）

## 待确认格式

按发言开始时间升序排列；若某小节为空则省略，两类均为空则不保留 `## 待确认`：

```md
## 待确认

### AI 已修复，请确认

- `12:34` 嘉宾
  - 原句：`...`
  - 已改：`...`
  - 人工确认：

### 必须人工校验

- `28:15` 嘉宾
  - 原句：`...`
  - 问题：金额/产品名粘连，无法靠上下文可靠还原。
  - 人工确认：
```
