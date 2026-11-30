# xiaoyuzhou-transcript-skill

把小宇宙（Xiaoyuzhou FM）公开单集播客下载原始音频，通过**双轨云端 ASR + 自动降级**转写为高精度、带说话人分离与时间戳的逐字稿，并支持**疑似错词自动切片直听原声复核**。

零第三方 Python 依赖（仅需 Python 3.10+、系统 `curl` 与 `ffmpeg`）。

## 为什么做双轨架构？

我们在一段 3 分 45 秒、密集包含 12 个中英混杂 AI 产品名（`Seedance`、`Veo 3`、`MiniMax`、`Liblib`、`Cursor`、`Personal Agent`、`OpenClaw`、`肖弘`、`Muse`、`Manus`、`Slack`、`WorkBuddy`）与 15+ 次快节奏切换的真实播客上做了实测：

| 模型 / API | 耗时 | 专有名词裸命中 | 说话人分离表现 | 参考单价 |
| --- | --- | --- | --- | --- |
| **阿里云 `qwen-audio-3.0-asr-flash-filetrans`** | 12.9s | **9 / 12** | 不支持 | 0.792 元/h（开通送 10h） |
| **火山豆包录音文件识别 2.0（`volc.seedasr.auc`）** | 68.6s | 5 / 12 | **切换边界最准（零粘连）** | 0.80 元/h |
| 阿里云 `fun-asr` | 13.2s | 2 / 12 | 稳定，偶有 1–2s 边界粘连 | 0.792 元/h（开通送 10h） |
| 阿里云 `paraformer-v2` | 12.9s | 0 / 12 | 稳定 | 0.288 元/h（**每月送 10h**） |

因此本 Skill 默认采用 **「质量顶配 + 自动降级」**：

- **文字轨**：优先阿里云 `qwen-audio-3.0-asr-flash-filetrans`（自动把标题与 Shownotes 喂给 `context`），自动降级 `fun-asr` → `paraformer-v2` → `volc`。
- **说话人轨（与文字轨并行）**：优先火山豆包 2.0（`volc.seedasr.auc`），未配火山 Key 时自动降级 `paraformer-v2`（每月免费 10h）→ `fun-asr`。
- **智能对齐**：按时间戳最大重叠将说话人标签贴到 `qwen` 逐字稿上，并按 `--speaker-count` 自动过滤掉消音音效或单字插话产生的孤立噪音 ID。
- **切片复听**：内置 `--clip-from-jsonl` / `--clip-spec` 一键切出疑似错词原声 MP3，配合多模态 AI 直接听原声核准。

## 安装 Skill

```bash
npx skills add apple-ouyang/xiaoyuzhou-transcript-skill
```

或直接克隆到本地 skills 目录：

```bash
git clone https://github.com/apple-ouyang/xiaoyuzhou-transcript-skill.git ~/.agents/skills/xiaoyuzhou-transcript
```

## 配置 API Key

至少配置以下环境变量之一（双轨顶配推荐两个都配）：

```bash
# 阿里云百炼（文字轨主力 + 说话人轨免费降级）
export DASHSCOPE_API_KEY="sk-..."

# 火山引擎豆包语音 2.0（可选，顶配说话人时间轴）
# 获取地址：https://console.volcengine.com/speech/new/setting/apikeys?projectName=default
# 开通模型：https://console.volcengine.com/speech/service/10035
export VOLC_SPEECH_API_KEY="..."
```

## 快速使用

```bash
# 1. 双轨顶配（自动降级）：下载原始音频 + 并行转写对齐
python3 scripts/xiaoyuzhou_transcript.py \
  "https://www.xiaoyuzhoufm.com/episode/<eid>" \
  --output-dir "./notes" \
  --audio-dir ".xiaoyuzhou-audio" \
  --diarize \
  --speaker-count 2

# 2. 单人口播（极速省钱，仅跑 qwen-audio）
python3 scripts/xiaoyuzhou_transcript.py \
  "https://www.xiaoyuzhoufm.com/episode/<eid>" \
  --output-dir "./notes" \
  --no-diarize

# 3. 离线映射真实说话人姓名并重渲染
python3 scripts/xiaoyuzhou_transcript.py \
  --from-raw "./notes/raw/<base>.meta.json" \
  --output-dir "./notes" \
  --speaker-map "0=主播,1=嘉宾" \
  --no-overwrite-top

# 4. 疑似错词切片复听（自动按正则从 segments.jsonl 切出 15-35s 原声 MP3）
python3 scripts/xiaoyuzhou_transcript.py \
  --clip-audio ".xiaoyuzhou-audio/<eid>/<audio>.m4a" \
  --clip-from-jsonl "./notes/raw/<base>.segments.jsonl" \
  --clip-query "疑似词1|疑似词2" \
  --clip-out "tmp/clips"
```

## 产物结构

```text
.xiaoyuzhou-audio/<eid>/
  <YYYY-MM-DD>-<title>.m4a              # 原始音频（建议 gitignore）

<output-dir>/
  <YYYY-MM-DD>-<title>.md               # 顶层可读笔记（初稿 -> AI 订正版）
  raw/
    <YYYY-MM-DD>-<title>.meta.json      # 元数据、Shownotes、章节、本地音频路径
    <YYYY-MM-DD>-<title>.asr.json       # 文字轨原始 JSON
    <YYYY-MM-DD>-<title>.diarization.json # 说话人轨原始 JSON（双轨模式）
    <YYYY-MM-DD>-<title>.segments.jsonl # 逐段 JSONL（起止秒 + 对齐后说话人）
    <YYYY-MM-DD>-<title>.segments.vtt   # WebVTT 字幕
    <YYYY-MM-DD>-<title>.speaker.md     # 忠实阅读版（连续同说话人合并）
    manifest.json                       # 归档索引
```

## License

MIT
