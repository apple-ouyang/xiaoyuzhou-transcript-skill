---
name: xiaoyuzhou-transcript
description: >
  把小宇宙（xiaoyuzhoufm.com）单集播客下载原始音频，通过双轨云端 ASR（阿里云 Qwen-Audio 高精度文字 + 火山豆包 2.0 / Paraformer 说话人时间轴，自动降级）转写为带时间戳和说话人分离的逐字稿，并支持疑似错词自动切片听原声复核与 AI 修复版 Markdown 归档。
  用户给出小宇宙链接（xiaoyuzhoufm.com/episode/...）、说「转录小宇宙」「下载小宇宙音频」「把这期播客转成文字」「小宇宙逐字稿」「整理这期小宇宙播客」时使用，即使未点名本 skill 也应触发。
  不要用于视频网站抓取、腾讯会议官方录制页抓取或纯本地非小宇宙音频转写。
---

# 小宇宙播客转录（双轨顶配 + 自动降级）

把公开的小宇宙单集播客链接转为可长期复核的归档：下载原始音频、双轨云端 ASR 并行转写对齐、沉淀 `raw/` 机器底稿，并支持疑似错词切片直听原声复核与 AI 修复成稿。

## 为什么采用双轨架构（实测依据）

在同一段 3 分 45 秒中英混杂高难度播客实测中：

- **文字轨主力**：阿里云百炼 `qwen-audio-3.0-asr-flash-filetrans` 专有名词裸命中率 **9/12**（明显高于 `fun-asr` 2/12、`paraformer-v2` 0/12 和火山豆包 2.0 5/12），但不支持说话人分离。
- **说话人轨主力**：火山豆包录音文件识别 2.0（`volc.seedasr.auc`）快节奏对谈边界最准（零粘连）；若未配 `VOLC_SPEECH_API_KEY`，自动降级到阿里云 `paraformer-v2`（每月 10 小时免费）→ `fun-asr`。
- 两路并行执行后按时间戳最大重叠自动合并，并按 `--speaker-count` 过滤掉消音音效或极短单字噪音 ID。

## 边界与默认规则

- **只走云端 ASR，禁止退回本地 whisper**：本地 whisper 缺乏上下文且长音频易出现重复幻觉。
- **密钥只读环境变量**：
  - `DASHSCOPE_API_KEY`（阿里云百炼，用于 `qwen-audio` / `paraformer-v2` / `fun-asr`）
  - `VOLC_SPEECH_API_KEY`（可选，火山引擎豆包语音 `X-Api-Key`，用于顶配说话人时间轴）
  - 至少配置其一即可运行；支持 `--env-file <path>` 加载本地 `.env`。严禁把密钥写入命令行参数、日志、聊天或笔记。
- **媒体不进 Git**：原始音频默认保存到 `.xiaoyuzhou-audio/<eid>/`（请确保 `.xiaoyuzhou-audio/` 在 `.gitignore` 中），笔记内通过相对路径和 `<audio>` 标签关联。
- **只处理公开单集**：付费或需登录的单集没有公开 `enclosure.url`，脚本会明确报错。

## 输出结构

```text
.xiaoyuzhou-audio/<eid>/
  <YYYY-MM-DD>-<slug>.m4a               # 原始音频（建议 gitignore）

<output-dir>/
  <YYYY-MM-DD>-<slug>.md                # 顶层可读笔记（初稿由脚本生成，最终由 AI 修复）
  raw/
    <YYYY-MM-DD>-<slug>.meta.json       # 单集元数据、shownotes、章节、音频路径
    <YYYY-MM-DD>-<slug>.asr.json        # 文字轨原始 ASR JSON
    <YYYY-MM-DD>-<slug>.diarization.json # 说话人轨原始 JSON（双轨模式生成）
    <YYYY-MM-DD>-<slug>.segments.jsonl  # 机器消费，一行一段（含起止秒与对齐后的说话人）
    <YYYY-MM-DD>-<slug>.segments.vtt    # WebVTT 字幕
    <YYYY-MM-DD>-<slug>.speaker.md      # 忠实阅读版（连续同说话人合并，带 [HH:MM:SS]）
    manifest.json                       # 归档清单与路径索引
```

## 工作流

### 1. 运行脚本下载原始音频并双轨转写

```bash
python3 scripts/xiaoyuzhou_transcript.py \
  "https://www.xiaoyuzhoufm.com/episode/<eid>" \
  --output-dir "<目标笔记目录>" \
  --audio-dir ".xiaoyuzhou-audio" \
  --diarize \
  --speaker-count 2
```

常用参数：

- `--env-file <.env>`：从指定 `.env` 文件加载环境变量。
- `--no-diarize`：单人口播模式，仅跑 `qwen-audio` 文字轨（省钱且最快）。
- `--backend <model>`：强制单轨模式并指定模型（`qwen` / `fun-asr` / `paraformer-v2` / `volc`）。
- `--text-fallback`：文字轨降级序列，默认 `qwen-audio-3.0-asr-flash-filetrans,fun-asr,paraformer-v2,volc`。
- `--diarize-fallback`：说话人轨降级序列，默认 `volc,paraformer-v2,fun-asr`。
- `--vocabulary-id <vocab_id>`：阿里云百炼热词表 ID（供 `fun-asr` / `paraformer-v2`）。
- `--vocab-file <vocab.json>`：本地 `{词: weight}` 热词 JSON（供 `qwen`）。
- `--from-raw <meta.json>` + `--speaker-map "0=主播,1=嘉宾"`：离线重渲染 `raw/` 与初稿（加 `--no-overwrite-top` 可保护已订正的顶层笔记）。

### 2. 疑似错词切片直听原声复核

遇到未入词表的新产品名、冷门英文名或疑似消音片段时，不要硬猜，用脚本按 `segments.jsonl` 切出 15–35 秒原声 MP3，再用支持音频读取的工具直接听原声并联网核对拼写：

```bash
python3 scripts/xiaoyuzhou_transcript.py \
  --clip-audio ".xiaoyuzhou-audio/<eid>/<audio>.m4a" \
  --clip-from-jsonl "<output-dir>/raw/<base>.segments.jsonl" \
  --clip-query "疑似词1|疑似词2" \
  --clip-out "tmp/xiaoyuzhou-clips"
```

### 3. AI 修复与成稿

阅读 `references/ai-fix-rules.md`，基于 `raw/*.speaker.md`、`raw/*.meta.json` 和 `raw/*.segments.jsonl` 完成：

1. 根据开场自我介绍与 Shownotes 确认 `说话人 0/1/...` 的真实姓名，并用 `--from-raw --speaker-map` 同步底稿。
2. 逐一检查所有 `### 说话人` 切换边界，将声纹滞后导致的半句粘连归回正确说话人。
3. 撰写 `## 核心摘要`，修正明显 ASR 误录与专有名词拼写，保留原话风格；无法确认的项放入文末 `## 待确认`。
4. 将顶层 Markdown frontmatter 的 `version` 更新为 `AI 修复版`。

## 验证

```bash
python3 -m py_compile scripts/xiaoyuzhou_transcript.py
python3 -m unittest discover -s tests -v
```
