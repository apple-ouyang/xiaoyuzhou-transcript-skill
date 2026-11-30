#!/usr/bin/env python3
"""Download Xiaoyuzhou podcast audio and transcribe with dual-track ASR + automatic fallback.

Default dual-track strategy (when --diarize is enabled):
  - Text track:        Alibaba DashScope qwen-audio-3.0-asr-flash-filetrans (highest accuracy for CN/EN terms)
                       fallback -> fun-asr -> paraformer-v2 -> volcengine
  - Diarization track: Volcengine SeedASR 2.0 (volc.seedasr.auc, cleanest speaker boundaries)
                       fallback -> paraformer-v2 -> fun-asr
  Both tracks run in parallel and are aligned by maximum timestamp overlap, filtering out
  short noise speaker IDs (e.g. bleeps / 1-char interjections) when --speaker-count is set.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)
DASHSCOPE_BASE = "https://dashscope.aliyuncs.com/api/v1"
VOLC_SUBMIT_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit"
VOLC_QUERY_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query"
VOLC_DEFAULT_RESOURCE_ID = "volc.seedasr.auc"

DEFAULT_TEXT_FALLBACK = "qwen-audio-3.0-asr-flash-filetrans,fun-asr,paraformer-v2,volc"
DEFAULT_DIARIZE_FALLBACK = "volc,paraformer-v2,fun-asr"
SHANGHAI_TZ = timezone(timedelta(hours=8))

QUOTA_KEYWORDS = (
    "arrear",
    "quota",
    "insufficient",
    "freeallocated",
    "allocationexceeded",
    "balance",
    "欠费",
    "额度",
    "余额",
    "配额",
    "免费额度",
)

MODEL_ALIASES = {
    "qwen": "qwen-audio-3.0-asr-flash-filetrans",
    "qwen3": "qwen3-asr-flash-filetrans",
    "qwen-audio-3.0-asr-flash-filetrans": "qwen-audio-3.0-asr-flash-filetrans",
    "funasr": "fun-asr",
    "fun-asr": "fun-asr",
    "paraformer": "paraformer-v2",
    "paraformer-v2": "paraformer-v2",
    "volc": "volc",
    "volcengine": "volc",
    "seedasr": "volc",
    "doubao": "volc",
}


class BackendUnavailableError(RuntimeError):
    """Raised when a backend is missing credentials, out of quota, or temporarily failed."""


class ShownotesHTMLParser(HTMLParser):
    """Convert Xiaoyuzhou shownotes HTML into readable Markdown + chapter list."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.chapters: list[dict[str, Any]] = []
        self._in_strong = False
        self._in_li = False
        self._current_ts: int | None = None
        self._capture_chapter_text = False
        self._chapter_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "p":
            if not self._in_li and self.parts and not self.parts[-1].endswith("\n"):
                self.parts.append("\n")
        elif tag == "br":
            self.parts.append("\n")
        elif tag in ("strong", "b"):
            self._in_strong = True
            self.parts.append("**")
        elif tag == "li":
            self._in_li = True
            self.parts.append("- ")
        elif tag == "a":
            ts = attr_map.get("data-timestamp")
            if ts and ts.isdigit():
                self._current_ts = int(ts)
                self._capture_chapter_text = True
                self._chapter_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("strong", "b") and self._in_strong:
            self.parts.append("**")
            self._in_strong = False
        elif tag == "li":
            self._in_li = False
            if self._current_ts is not None:
                title = "".join(self._chapter_buf).strip()
                if title:
                    self.chapters.append(
                        {
                            "timestamp_seconds": self._current_ts,
                            "timestamp": format_clock(self._current_ts),
                            "title": title,
                        }
                    )
                self._current_ts = None
                self._capture_chapter_text = False
                self._chapter_buf = []
            self.parts.append("\n")
        elif tag == "p":
            if not self._in_li:
                self.parts.append("\n")
        elif tag == "a":
            if self._current_ts is not None:
                self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        text = html.unescape(data)
        self.parts.append(text)
        if self._capture_chapter_text:
            if not re.fullmatch(r"\s*\d{1,2}:\d{2}(?::\d{2})?\s*", text):
                self._chapter_buf.append(text)

    def get_markdown(self) -> str:
        raw = "".join(self.parts)
        lines = [line.rstrip() for line in raw.splitlines()]
        cleaned: list[str] = []
        blank = 0
        for line in lines:
            if not line.strip():
                blank += 1
                if blank <= 1:
                    cleaned.append("")
            else:
                blank = 0
                cleaned.append(line)
        return "\n".join(cleaned).strip()


def load_env(path: Path | None) -> None:
    if path is None or not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'").strip('"'))


def extract_eid(url_or_eid: str) -> str:
    value = url_or_eid.strip()
    m = re.search(r"xiaoyuzhoufm\.com/episode/([A-Za-z0-9]+)", value)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{16,32}", value):
        return value
    raise SystemExit(f"无法识别小宇宙单集链接或 eid: {url_or_eid}")


def sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "｜", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.strip(". ")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned or "untitled"


def parse_pub_date(pub_date: str | None) -> tuple[str, str]:
    if not pub_date:
        return ("unknown-date", "")
    try:
        dt = datetime.fromisoformat(pub_date.replace("Z", "+00:00"))
        local = dt.astimezone(SHANGHAI_TZ)
        return (local.strftime("%Y-%m-%d"), local.strftime("%Y-%m-%d %H:%M"))
    except ValueError:
        m = re.match(r"(\d{4}-\d{2}-\d{2})", pub_date)
        return (m.group(1) if m else "unknown-date", pub_date)


def format_clock(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_clock(spec: str) -> float:
    """Parse 'SS', 'MM:SS', or 'HH:MM:SS' into seconds."""
    text = spec.strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    parts = text.split(":")
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    raise ValueError(f"无法解析时间戳: {spec}")


def format_vtt_ts(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def load_vocab_file(path: Path | None) -> dict[str, int]:
    if path is None:
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit("vocab JSON 必须是 {词: weight} 对象")
    return {str(k): int(v) for k, v in raw.items()}


def plan_clips_from_spec(spec: str) -> list[dict[str, Any]]:
    plans: list[dict[str, Any]] = []
    for idx, item in enumerate(spec.split(","), 1):
        item = item.strip()
        if not item:
            continue
        if "+" in item:
            start_s, dur_s = item.split("+", 1)
            start = parse_clock(start_s)
            dur = max(1.0, float(dur_s))
        elif "-" in item:
            start_s, end_s = item.split("-", 1)
            start = parse_clock(start_s)
            dur = max(1.0, parse_clock(end_s) - start)
        else:
            start = max(0.0, parse_clock(item) - 3.0)
            dur = 20.0
        plans.append({"label": f"clip_{idx:02d}", "start_seconds": round(start, 2), "duration_seconds": round(dur, 2)})
    return plans


def plan_clips_from_jsonl(
    segments: list[dict[str, Any]],
    query_regex: str,
    pad_before: float = 3.0,
    pad_after: float = 4.0,
    merge_gap: float = 30.0,
    max_duration: float = 35.0,
) -> list[dict[str, Any]]:
    hits = [s for s in segments if re.search(query_regex, s.get("text") or "", re.I)]
    groups: list[list[dict[str, Any]]] = []
    for hit in hits:
        if not groups or hit["start_seconds"] - groups[-1][-1]["end_seconds"] > merge_gap:
            groups.append([hit])
        else:
            groups[-1].append(hit)
    plans: list[dict[str, Any]] = []
    for idx, grp in enumerate(groups, 1):
        start = max(0.0, grp[0]["start_seconds"] - pad_before)
        end = grp[-1]["end_seconds"] + pad_after
        dur = min(max_duration, max(10.0, end - start))
        plans.append(
            {
                "label": f"hit_{idx:02d}_{format_clock(start).replace(':', '-')}",
                "start_seconds": round(start, 2),
                "duration_seconds": round(dur, 2),
                "matched_text": " / ".join(x["text"] for x in grp),
            }
        )
    return plans


def extract_audio_clips(audio_path: Path, out_dir: Path, plans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not audio_path.is_file():
        raise SystemExit(f"找不到音频文件: {audio_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for plan in plans:
        dest = out_dir / f"{plan['label']}.mp3"
        completed = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{plan['start_seconds']:.2f}",
                "-t",
                f"{plan['duration_seconds']:.2f}",
                "-i",
                str(audio_path),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-b:a",
                "64k",
                str(dest),
            ],
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            raise RuntimeError(f"ffmpeg 切片失败 ({plan['label']}): {completed.stderr.strip()}")
        item = dict(plan)
        item["clip_path"] = str(dest)
        results.append(item)
    return results


def parse_episode_html(html_text: str, source_url: str) -> dict[str, Any]:
    m = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        html_text,
        re.S,
    )
    if not m:
        raise RuntimeError("页面中未找到 __NEXT_DATA__，小宇宙页面结构可能变更或请求被拦截")
    data = json.loads(m.group(1))
    ep = data.get("props", {}).get("pageProps", {}).get("episode") or {}
    if not ep:
        raise RuntimeError("未在 __NEXT_DATA__ 中找到 episode 数据")

    enclosure = ep.get("enclosure") or {}
    audio_url = enclosure.get("url") or (ep.get("media") or {}).get("source", {}).get("url") or ""
    podcast = ep.get("podcast") or {}
    shownotes_html = ep.get("shownotes") or ep.get("description") or ""
    parser = ShownotesHTMLParser()
    parser.feed(shownotes_html)
    shownotes_md = parser.get_markdown()

    date_str, datetime_str = parse_pub_date(ep.get("pubDate"))
    eid = ep.get("eid") or extract_eid(source_url)
    canonical_url = f"https://www.xiaoyuzhoufm.com/episode/{eid}"

    return {
        "eid": eid,
        "source_url": canonical_url,
        "input_url": source_url,
        "title": (ep.get("title") or "").strip(),
        "podcast_pid": podcast.get("pid") or ep.get("pid") or "",
        "podcast_title": (podcast.get("title") or "").strip(),
        "podcast_author": (podcast.get("author") or "").strip(),
        "pub_date_raw": ep.get("pubDate") or "",
        "published_date": date_str,
        "published_at": datetime_str,
        "duration_seconds": int(ep.get("duration") or 0),
        "audio_url": audio_url,
        "pay_type": ep.get("payType") or "",
        "is_private_media": bool(ep.get("isPrivateMedia")),
        "shownotes_markdown": shownotes_md,
        "chapters": parser.chapters,
    }


def fetch_episode_meta(url_or_eid: str) -> dict[str, Any]:
    eid = extract_eid(url_or_eid)
    canonical_url = f"https://www.xiaoyuzhoufm.com/episode/{eid}"
    req = urllib.request.Request(
        canonical_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        html_text = resp.read().decode("utf-8", errors="replace")
    return parse_episode_html(html_text, url_or_eid)


def download_audio(audio_url: str, dest_path: Path, force: bool = False) -> Path:
    if not audio_url:
        raise RuntimeError("该单集没有公开 audio_url（可能是付费或私密内容），无法下载")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if dest_path.exists() and dest_path.stat().st_size > 0 and not force:
        print(f"[音频] 已存在，跳过下载: {dest_path}", file=sys.stderr)
        return dest_path
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    print(f"[音频] 下载中 -> {dest_path}", file=sys.stderr)
    completed = subprocess.run(
        [
            "curl",
            "-fsSL",
            "--retry",
            "3",
            "--retry-delay",
            "2",
            "-A",
            USER_AGENT,
            "-o",
            str(tmp_path),
            audio_url,
        ],
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"下载音频失败: {completed.stderr.strip()}")
    tmp_path.replace(dest_path)
    size_mb = dest_path.stat().st_size / (1024 * 1024)
    print(f"[音频] 下载完成: {dest_path} ({size_mb:.2f} MB)", file=sys.stderr)
    return dest_path


def probe_audio_duration(audio_path: Path) -> float | None:
    try:
        completed = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return float(completed.stdout.strip())
    except FileNotFoundError:
        return None
    return None


def _is_quota_error(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in QUOTA_KEYWORDS)


def _dashscope_request(
    path: str,
    api_key: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{DASHSCOPE_BASE}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if _is_quota_error(err_body) or exc.code in (401, 402, 403, 429):
            raise BackendUnavailableError(f"DashScope HTTP {exc.code}: {err_body[:300]}") from exc
        raise RuntimeError(f"DashScope HTTP {exc.code}: {err_body[:500]}") from exc


def build_dashscope_payload(
    model: str,
    audio_url: str,
    diarize: bool,
    speaker_count: int | None,
    language_hints: list[str],
    context_text: str | None = None,
    vocabulary_id: str | None = None,
    inline_vocab: dict[str, int] | None = None,
) -> dict[str, Any]:
    if model.startswith("qwen"):
        input_obj: dict[str, Any] = {"file_urls": [audio_url]}
        if context_text:
            input_obj["context"] = [
                {"role": "user", "content": [{"type": "input_text", "text": context_text}]}
            ]
        qwen_params: dict[str, Any] = {
            "channel_id": [0],
            "language_hints": language_hints,
            "diarization_enabled": False,
        }
        if inline_vocab:
            qwen_params["vocabulary"] = inline_vocab
        return {
            "model": model,
            "input": input_obj,
            "parameters": qwen_params,
        }
    params: dict[str, Any] = {
        "channel_id": [0],
        "language_hints": language_hints,
        "diarization_enabled": bool(diarize),
    }
    if diarize and speaker_count and speaker_count > 0:
        params["speaker_count"] = speaker_count
    if vocabulary_id:
        params["vocabulary_id"] = vocabulary_id
    return {
        "model": model,
        "input": {"file_urls": [audio_url]},
        "parameters": params,
    }


def _call_dashscope_once(
    model: str,
    audio_url: str,
    diarize: bool,
    speaker_count: int | None,
    language_hints: list[str],
    context_text: str | None = None,
    vocabulary_id: str | None = None,
    inline_vocab: dict[str, int] | None = None,
    poll_interval: int = 6,
    max_wait_seconds: int = 3600,
) -> dict[str, Any]:
    api_key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if not api_key:
        raise BackendUnavailableError("未配置环境变量 DASHSCOPE_API_KEY")
    print(f"[ASR/DashScope] 提交任务: model={model}, diarize={diarize}", file=sys.stderr)
    payload = build_dashscope_payload(
        model=model,
        audio_url=audio_url,
        diarize=diarize,
        speaker_count=speaker_count,
        language_hints=language_hints,
        context_text=context_text,
        vocabulary_id=vocabulary_id,
        inline_vocab=inline_vocab,
    )
    submitted = _dashscope_request(
        "/services/audio/asr/transcription",
        api_key=api_key,
        method="POST",
        body=payload,
        extra_headers={"X-DashScope-Async": "enable"},
    )
    task_id = (submitted.get("output") or {}).get("task_id")
    if not task_id:
        detail = json.dumps(submitted, ensure_ascii=False)
        if _is_quota_error(detail):
            raise BackendUnavailableError(detail[:300])
        raise RuntimeError(f"DashScope 未返回 task_id: {detail[:400]}")

    started_at = time.monotonic()
    while True:
        if time.monotonic() - started_at > max_wait_seconds:
            raise RuntimeError(f"DashScope 轮询超时（>{max_wait_seconds}s）: task_id={task_id}")
        time.sleep(poll_interval)
        task = _dashscope_request(f"/tasks/{task_id}", api_key=api_key)
        status = (task.get("output") or {}).get("task_status")
        print(f"[ASR/DashScope:{model}] status={status}", file=sys.stderr)
        if status == "SUCCEEDED":
            break
        if status in ("FAILED", "CANCELED", "UNKNOWN"):
            detail = json.dumps(task, ensure_ascii=False)
            if _is_quota_error(detail):
                raise BackendUnavailableError(detail[:300])
            raise RuntimeError(f"DashScope 任务失败 ({status}): {detail[:500]}")

    output = task.get("output") or {}
    results = output.get("results")
    if results is None and output.get("result"):
        results = [output["result"]]
    if isinstance(results, dict):
        results = [results]
    if not results:
        raise RuntimeError(f"DashScope 未返回 results: {json.dumps(task, ensure_ascii=False)[:400]}")
    first = results[0]
    if first.get("subtask_status") == "FAILED":
        detail = json.dumps(first, ensure_ascii=False)
        if _is_quota_error(detail):
            raise BackendUnavailableError(detail[:300])
        raise RuntimeError(f"DashScope 子任务失败: {detail[:400]}")
    trans_url = first.get("transcription_url") or first.get("url")
    if not trans_url:
        return first
    with urllib.request.urlopen(trans_url, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def infer_audio_format(audio_url: str) -> str:
    ext = Path(urllib.parse.urlparse(audio_url).path).suffix.lower().lstrip(".")
    if ext in ("mp3", "wav", "ogg", "m4a", "aac", "flac", "raw"):
        return ext
    return "m4a"


def build_volc_payload(
    audio_url: str,
    diarize: bool = True,
    ssd_version: str = "200",
    audio_format: str | None = None,
) -> dict[str, Any]:
    req_obj: dict[str, Any] = {
        "model_name": "bigmodel",
        "enable_itn": True,
        "enable_punc": True,
        "show_utterances": True,
        "enable_speaker_info": bool(diarize),
    }
    if diarize and ssd_version:
        req_obj["ssd_version"] = ssd_version
    return {
        "user": {"uid": "xiaoyuzhou-transcript"},
        "audio": {"url": audio_url, "format": audio_format or infer_audio_format(audio_url)},
        "request": req_obj,
    }


def _volc_post(url: str, headers: dict[str, str], body: dict[str, Any]) -> tuple[dict[str, str], str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return ({k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return ({k.lower(): v for k, v in exc.headers.items()}, exc.read().decode("utf-8", errors="replace"))


def _call_volc_once(
    audio_url: str,
    diarize: bool = True,
    resource_id: str = VOLC_DEFAULT_RESOURCE_ID,
    ssd_version: str = "200",
    poll_interval: int = 5,
    max_wait_seconds: int = 3600,
) -> dict[str, Any]:
    api_key = os.environ.get("VOLC_SPEECH_API_KEY", "").strip()
    if not api_key:
        raise BackendUnavailableError("未配置环境变量 VOLC_SPEECH_API_KEY")
    req_id = str(uuid.uuid4())
    print(f"[ASR/Volc] 提交任务: resource={resource_id}, diarize={diarize}", file=sys.stderr)
    submit_headers = {
        "Content-Type": "application/json",
        "X-Api-Key": api_key,
        "X-Api-Resource-Id": resource_id,
        "X-Api-Request-Id": req_id,
        "X-Api-Sequence": "-1",
    }
    payload = build_volc_payload(audio_url=audio_url, diarize=diarize, ssd_version=ssd_version)
    sub_h, sub_body = _volc_post(VOLC_SUBMIT_URL, submit_headers, payload)
    code = sub_h.get("x-api-status-code", "")
    msg = sub_h.get("x-api-message", "")
    if code != "20000000":
        raise BackendUnavailableError(f"Volc submit 失败: status={code} msg={msg} {sub_body[:200]}")

    query_headers = {
        "Content-Type": "application/json",
        "X-Api-Key": api_key,
        "X-Api-Resource-Id": resource_id,
        "X-Api-Request-Id": req_id,
    }
    started_at = time.monotonic()
    while True:
        if time.monotonic() - started_at > max_wait_seconds:
            raise RuntimeError(f"Volc 轮询超时（>{max_wait_seconds}s）: req_id={req_id}")
        time.sleep(poll_interval)
        qh, qbody = _volc_post(VOLC_QUERY_URL, query_headers, {})
        qcode = qh.get("x-api-status-code", "")
        qmsg = qh.get("x-api-message", "")
        if qcode == "20000000":
            print("[ASR/Volc] status=SUCCEEDED", file=sys.stderr)
            return json.loads(qbody)
        if qcode in ("20000001", "20000002"):
            print(f"[ASR/Volc] status={qcode} ({qmsg})", file=sys.stderr)
            continue
        raise BackendUnavailableError(f"Volc query 失败: status={qcode} msg={qmsg} {qbody[:200]}")


def run_with_fallback(
    models: list[str],
    audio_url: str,
    diarize: bool,
    speaker_count: int | None,
    language_hints: list[str],
    context_text: str | None = None,
    vocabulary_id: str | None = None,
    inline_vocab: dict[str, int] | None = None,
    volc_resource_id: str = VOLC_DEFAULT_RESOURCE_ID,
) -> tuple[str, dict[str, Any]]:
    errors: list[str] = []
    for raw_model in models:
        model = MODEL_ALIASES.get(raw_model.strip().lower(), raw_model.strip())
        try:
            if model == "volc":
                data = _call_volc_once(audio_url=audio_url, diarize=diarize, resource_id=volc_resource_id)
                return ("volc-seedasr-2.0", data)
            data = _call_dashscope_once(
                model=model,
                audio_url=audio_url,
                diarize=diarize,
                speaker_count=speaker_count,
                language_hints=language_hints,
                context_text=context_text,
                vocabulary_id=vocabulary_id,
                inline_vocab=inline_vocab,
            )
            return (model, data)
        except (BackendUnavailableError, RuntimeError) as exc:
            print(f"[ASR] 后端 {model} 不可用，尝试降级: {exc}", file=sys.stderr)
            errors.append(f"{model}: {exc}")
            continue
    raise RuntimeError("所有 ASR 后端均不可用:\n  - " + "\n  - ".join(errors))


def extract_raw_segments(asr_json: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse either DashScope JSON (`transcripts[].sentences[]`) or Volcengine JSON (`result.utterances[]`)."""
    segments: list[dict[str, Any]] = []

    # Format 1: Volcengine SeedASR
    if isinstance(asr_json.get("result"), dict) and "utterances" in asr_json["result"]:
        for u in asr_json["result"].get("utterances") or []:
            text = (u.get("text") or "").strip()
            if not text:
                continue
            start_ms = u.get("start_time")
            end_ms = u.get("end_time")
            start_sec = (start_ms / 1000.0) if isinstance(start_ms, (int, float)) else 0.0
            end_sec = (end_ms / 1000.0) if isinstance(end_ms, (int, float)) else start_sec
            raw_spk = (u.get("additions") or {}).get("speaker")
            segments.append(
                {
                    "start_seconds": round(start_sec, 3),
                    "end_seconds": round(end_sec, 3),
                    "speaker_id": "" if raw_spk is None else str(raw_spk),
                    "text": text,
                }
            )
        segments.sort(key=lambda item: (item["start_seconds"], item["end_seconds"]))
        return segments

    # Format 2: DashScope (qwen / fun-asr / paraformer)
    for tr in asr_json.get("transcripts") or []:
        sentences = tr.get("sentences") or []
        for s in sentences:
            text = (s.get("text") or s.get("Text") or "").strip()
            if not text:
                continue
            begin_ms = s.get("begin_time")
            end_ms = s.get("end_time")
            start_sec = (begin_ms / 1000.0) if isinstance(begin_ms, (int, float)) else 0.0
            end_sec = (end_ms / 1000.0) if isinstance(end_ms, (int, float)) else start_sec
            raw_spk = s.get("speaker_id")
            segments.append(
                {
                    "start_seconds": round(start_sec, 3),
                    "end_seconds": round(end_sec, 3),
                    "speaker_id": "" if raw_spk is None else str(raw_spk),
                    "text": text,
                }
            )
        if not sentences and tr.get("text"):
            segments.append(
                {
                    "start_seconds": 0.0,
                    "end_seconds": 0.0,
                    "speaker_id": "",
                    "text": str(tr["text"]).strip(),
                }
            )
    segments.sort(key=lambda item: (item["start_seconds"], item["end_seconds"]))
    return segments


def filter_major_speaker_spans(
    diarize_segments: list[dict[str, Any]],
    speaker_count: int | None = None,
) -> list[dict[str, Any]]:
    """Keep speaker spans belonging to the top-N speakers by speaking duration (filters bleep/noise IDs)."""
    spans = [s for s in diarize_segments if s.get("speaker_id")]
    if not spans:
        return []
    dur_by_spk: dict[str, float] = defaultdict(float)
    for s in spans:
        dur_by_spk[s["speaker_id"]] += max(0.05, s["end_seconds"] - s["start_seconds"])
    if speaker_count and speaker_count > 0 and len(dur_by_spk) > speaker_count:
        top_speakers = {
            spk
            for spk, _ in sorted(dur_by_spk.items(), key=lambda kv: kv[1], reverse=True)[:speaker_count]
        }
        spans = [s for s in spans if s["speaker_id"] in top_speakers]
    # Normalize speaker IDs to deterministic "0", "1", ... ordered by first appearance
    order: dict[str, str] = {}
    normalized: list[dict[str, Any]] = []
    for s in spans:
        raw_id = s["speaker_id"]
        if raw_id not in order:
            order[raw_id] = str(len(order))
        normalized.append(
            {
                "start_seconds": s["start_seconds"],
                "end_seconds": s["end_seconds"],
                "speaker_id": order[raw_id],
            }
        )
    return normalized


def align_speakers_to_segments(
    text_segments: list[dict[str, Any]],
    diarize_segments: list[dict[str, Any]],
    speaker_count: int | None = None,
) -> list[dict[str, Any]]:
    """Assign speaker_id to each text segment by maximum timestamp overlap with diarization spans."""
    spans = filter_major_speaker_spans(diarize_segments, speaker_count=speaker_count)
    if not spans:
        return [dict(s) for s in text_segments]

    aligned: list[dict[str, Any]] = []
    for seg in text_segments:
        s0, s1 = seg["start_seconds"], max(seg["end_seconds"], seg["start_seconds"] + 0.05)
        overlap_by_spk: dict[str, float] = defaultdict(float)
        for sp in spans:
            ov = min(s1, sp["end_seconds"]) - max(s0, sp["start_seconds"])
            if ov > 0:
                overlap_by_spk[sp["speaker_id"]] += ov
        if overlap_by_spk:
            best_spk = max(overlap_by_spk.items(), key=lambda kv: kv[1])[0]
        else:
            mid = (s0 + s1) / 2.0
            nearest = min(spans, key=lambda sp: abs(((sp["start_seconds"] + sp["end_seconds"]) / 2.0) - mid))
            best_spk = nearest["speaker_id"]
        item = dict(seg)
        item["speaker_id"] = best_spk
        aligned.append(item)
    return aligned


def parse_speaker_map(spec: str | None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if not spec:
        return mapping
    for item in spec.split(","):
        item = item.strip()
        if not item or "=" not in item:
            continue
        k, v = item.split("=", 1)
        mapping[k.strip()] = v.strip()
    return mapping


def normalize_segments(
    asr_json: dict[str, Any],
    speaker_map: dict[str, str],
    diarize_json: dict[str, Any] | None = None,
    speaker_count: int | None = None,
) -> list[dict[str, Any]]:
    base_segments = extract_raw_segments(asr_json)
    if diarize_json is not None:
        diarize_segments = extract_raw_segments(diarize_json)
        base_segments = align_speakers_to_segments(base_segments, diarize_segments, speaker_count=speaker_count)
    else:
        # Still filter noisy extra speakers if single-track diarization returned > speaker_count
        has_spk = any(s.get("speaker_id") for s in base_segments)
        if has_spk and speaker_count and speaker_count > 0:
            base_segments = align_speakers_to_segments(base_segments, base_segments, speaker_count=speaker_count)

    result: list[dict[str, Any]] = []
    for seg in base_segments:
        spk_id = seg.get("speaker_id") or ""
        speaker_name = "发言人" if not spk_id else speaker_map.get(spk_id, f"说话人 {spk_id}")
        result.append(
            {
                "start_seconds": seg["start_seconds"],
                "end_seconds": seg["end_seconds"],
                "speaker_id": spk_id,
                "speaker": speaker_name,
                "text": seg["text"],
            }
        )
    return result


def render_vtt(segments: list[dict[str, Any]]) -> str:
    lines = ["WEBVTT", ""]
    for idx, seg in enumerate(segments, 1):
        start = format_vtt_ts(seg["start_seconds"])
        end = format_vtt_ts(max(seg["end_seconds"], seg["start_seconds"] + 0.1))
        speaker = seg["speaker"]
        prefix = f"{speaker}: " if speaker and speaker != "发言人" else ""
        lines.append(str(idx))
        lines.append(f"{start} --> {end}")
        lines.append(f"{prefix}{seg['text']}")
        lines.append("")
    return "\n".join(lines)


def render_speaker_markdown(meta: dict[str, Any], segments: list[dict[str, Any]]) -> str:
    asr_desc = meta.get("asr_model", "")
    if meta.get("diarize_model"):
        asr_desc = f"{asr_desc} + {meta['diarize_model']} (diarize)"
    lines = [
        f"# {meta['title']}（忠实阅读版）",
        "",
        f"- 播客：{meta['podcast_title']}",
        f"- 发布时间：{meta.get('published_at') or meta.get('published_date')}",
        f"- 时长：{format_clock(meta.get('duration_seconds', 0))}",
        f"- 链接：{meta['source_url']}",
        f"- ASR 模型：{asr_desc}",
        "",
    ]
    current_speaker: str | None = None
    paragraph_chunks: list[str] = []
    paragraph_start: float | None = None

    def flush() -> None:
        nonlocal paragraph_chunks, paragraph_start
        if not paragraph_chunks:
            return
        ts = format_clock(paragraph_start or 0.0)
        lines.append(f"[{ts}] " + "".join(paragraph_chunks))
        lines.append("")
        paragraph_chunks = []
        paragraph_start = None

    for seg in segments:
        spk = seg["speaker"]
        if spk != current_speaker:
            flush()
            current_speaker = spk
            lines.append(f"## {spk}")
            lines.append("")
            paragraph_start = seg["start_seconds"]
            paragraph_chunks = [seg["text"]]
        else:
            if sum(len(c) for c in paragraph_chunks) >= 450:
                flush()
                paragraph_start = seg["start_seconds"]
                paragraph_chunks = [seg["text"]]
            else:
                paragraph_chunks.append(seg["text"])
    flush()
    return "\n".join(lines).rstrip() + "\n"


def render_top_draft_markdown(
    meta: dict[str, Any],
    segments: list[dict[str, Any]],
    audio_rel_path: str | None,
    raw_speaker_rel_path: str,
) -> str:
    duration_str = format_clock(meta.get("duration_seconds", 0))
    asr_source = meta.get("asr_model", "")
    if meta.get("diarize_model"):
        asr_source = f"{asr_source}+{meta['diarize_model']}"
    lines = [
        "---",
        f'title: "{meta["title"].replace(chr(34), chr(39))}"',
        'source: "xiaoyuzhou"',
        f'podcast: "{meta["podcast_title"].replace(chr(34), chr(39))}"',
        f'podcast_author: "{meta["podcast_author"].replace(chr(34), chr(39))}"',
        f'eid: "{meta["eid"]}"',
        f'url: "{meta["source_url"]}"',
        f'published: "{meta["published_date"]}"',
        f'duration: "{duration_str}"',
        f'transcript_source: "{asr_source}"',
        'version: "结构化初稿"',
    ]
    if audio_rel_path:
        lines.append(f'audio_file: "{audio_rel_path}"')
    lines.extend(
        [
            "tags:",
            "  - podcast",
            "  - xiaoyuzhou",
            "---",
            "",
            f"# {meta['title']}",
            "",
            f"- 播客：{meta['podcast_title']}（{meta['podcast_author']}）",
            f"- 发布时间：{meta.get('published_at') or meta['published_date']}",
            f"- 时长：{duration_str}",
            f"- 原始链接：{meta['source_url']}",
            f"- 忠实阅读版底稿：`{raw_speaker_rel_path}`",
        ]
    )
    if audio_rel_path:
        lines.append(f"- 原始音频：`{audio_rel_path}`")
        lines.append("")
        lines.append(f'<audio controls src="{audio_rel_path}"></audio>')
    lines.append("")

    if meta.get("shownotes_markdown"):
        lines.extend(["## Shownotes", "", meta["shownotes_markdown"], ""])

    lines.extend(["## 逐字稿（结构化初稿）", ""])
    current_speaker: str | None = None
    buf: list[str] = []
    start_ts: float | None = None

    def flush() -> None:
        nonlocal buf, start_ts
        if not buf:
            return
        lines.append(f"[{format_clock(start_ts or 0.0)}] " + "".join(buf))
        lines.append("")
        buf = []
        start_ts = None

    for seg in segments:
        spk = seg["speaker"]
        if spk != current_speaker:
            flush()
            current_speaker = spk
            lines.append(f"### {spk}")
            lines.append("")
            start_ts = seg["start_seconds"]
            buf = [seg["text"]]
        else:
            if sum(len(c) for c in buf) >= 450:
                flush()
                start_ts = seg["start_seconds"]
                buf = [seg["text"]]
            else:
                buf.append(seg["text"])
    flush()
    return "\n".join(lines).rstrip() + "\n"


def update_manifest(raw_dir: Path, entry: dict[str, Any]) -> Path:
    manifest_path = raw_dir / "manifest.json"
    entries: list[dict[str, Any]] = []
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                entries = loaded
        except json.JSONDecodeError:
            entries = []
    entries = [item for item in entries if item.get("eid") != entry["eid"]]
    entries.append(entry)
    entries.sort(key=lambda item: (item.get("published_date") or "", item.get("eid") or ""))
    manifest_path.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def write_all_outputs(
    meta: dict[str, Any],
    asr_json: dict[str, Any],
    output_dir: Path,
    audio_path: Path | None,
    speaker_map: dict[str, str],
    diarize_json: dict[str, Any] | None = None,
    speaker_count: int | None = None,
    overwrite_top: bool = True,
) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    base_name = f"{meta['published_date']}-{sanitize_filename(meta['title'])}"
    meta_path = raw_dir / f"{base_name}.meta.json"
    asr_path = raw_dir / f"{base_name}.asr.json"
    diarize_path = raw_dir / f"{base_name}.diarization.json"
    jsonl_path = raw_dir / f"{base_name}.segments.jsonl"
    vtt_path = raw_dir / f"{base_name}.segments.vtt"
    speaker_md_path = raw_dir / f"{base_name}.speaker.md"
    top_md_path = output_dir / f"{base_name}.md"

    segments = normalize_segments(
        asr_json,
        speaker_map=speaker_map,
        diarize_json=diarize_json,
        speaker_count=speaker_count,
    )
    meta["segment_count"] = len(segments)
    meta["char_count"] = sum(len(seg["text"]) for seg in segments)
    if audio_path:
        meta["audio_path"] = str(audio_path)

    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    asr_path.write_text(json.dumps(asr_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if diarize_json is not None:
        diarize_path.write_text(json.dumps(diarize_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    jsonl_path.write_text(
        "".join(json.dumps(seg, ensure_ascii=False) + "\n" for seg in segments),
        encoding="utf-8",
    )
    vtt_path.write_text(render_vtt(segments), encoding="utf-8")
    speaker_md_path.write_text(render_speaker_markdown(meta, segments), encoding="utf-8")

    audio_rel: str | None = None
    if audio_path:
        try:
            audio_rel = os.path.relpath(audio_path.resolve(), output_dir.resolve())
        except ValueError:
            audio_rel = str(audio_path)

    raw_speaker_rel = f"raw/{speaker_md_path.name}"
    if overwrite_top or not top_md_path.exists():
        top_md_path.write_text(
            render_top_draft_markdown(meta, segments, audio_rel, raw_speaker_rel),
            encoding="utf-8",
        )

    manifest_entry: dict[str, Any] = {
        "eid": meta["eid"],
        "title": meta["title"],
        "podcast_title": meta["podcast_title"],
        "published_date": meta["published_date"],
        "duration_seconds": meta["duration_seconds"],
        "asr_model": meta.get("asr_model", ""),
        "diarize_model": meta.get("diarize_model", ""),
        "source_url": meta["source_url"],
        "audio_path": str(audio_path) if audio_path else "",
        "top_markdown": str(top_md_path),
        "speaker_markdown": str(speaker_md_path),
        "segments_jsonl": str(jsonl_path),
        "segments_vtt": str(vtt_path),
        "meta_json": str(meta_path),
        "asr_json": str(asr_path),
    }
    if diarize_json is not None:
        manifest_entry["diarization_json"] = str(diarize_path)
    manifest_path = update_manifest(raw_dir, manifest_entry)

    out_paths: dict[str, Path] = {
        "top_md": top_md_path,
        "meta_json": meta_path,
        "asr_json": asr_path,
        "segments_jsonl": jsonl_path,
        "segments_vtt": vtt_path,
        "speaker_md": speaker_md_path,
        "manifest": manifest_path,
    }
    if diarize_json is not None:
        out_paths["diarization_json"] = diarize_path
    return out_paths


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="小宇宙播客下载原始音频 + 双轨云端转写（自动降级）")
    parser.add_argument("url", nargs="?", help="小宇宙单集链接或 eid")
    parser.add_argument("--output-dir", type=Path, default=None, help="笔记输出目录（同时在其下创建 raw/）")
    parser.add_argument("--audio-dir", type=Path, default=Path(".xiaoyuzhou-audio"), help="原始音频目录")
    parser.add_argument("--env-file", type=Path, default=None, help="可选环境变量文件路径（如 .env）")
    parser.add_argument("--backend", default=None, help="强制单轨模式并指定单个模型（qwen/fun-asr/paraformer-v2/volc）")
    parser.add_argument("--text-fallback", default=DEFAULT_TEXT_FALLBACK, help="文字轨降级序列")
    parser.add_argument("--diarize-fallback", default=DEFAULT_DIARIZE_FALLBACK, help="说话人时间轴轨降级序列")
    parser.add_argument("--diarize", dest="diarize", action="store_true", default=True, help="开启说话人分离（默认开）")
    parser.add_argument("--no-diarize", dest="diarize", action="store_false", help="关闭说话人分离（单人口播推荐）")
    parser.add_argument("--speaker-count", type=int, default=2, help="说话人数量提示（默认 2，同时用于过滤噪音 ID）")
    parser.add_argument("--vocabulary-id", default=None, help="DashScope 热词表 ID（供 fun-asr / paraformer-v2 使用）")
    parser.add_argument("--vocab-file", type=Path, default=None, help="本地热词 JSON {词: weight}（供 qwen 模型使用）")
    parser.add_argument("--volc-resource-id", default=VOLC_DEFAULT_RESOURCE_ID, help="火山豆包语音资源 ID")
    parser.add_argument("--skip-download", action="store_true", help="跳过下载原始音频")
    parser.add_argument("--force-download", action="store_true", help="强制重新下载原始音频")
    parser.add_argument("--from-raw", type=Path, default=None, help="从已有 meta.json 重渲染（不重抓不重转）")
    parser.add_argument("--speaker-map", default=None, help='说话人映射，例如 "0=曲凯,1=刘小排"')
    parser.add_argument("--no-overwrite-top", action="store_true", help="重渲染时不覆盖顶层 Markdown")
    parser.add_argument("--clip-audio", type=Path, default=None, help="切片复听模式：本地音频路径")
    parser.add_argument("--clip-out", type=Path, default=Path("tmp/xiaoyuzhou-clips"), help="切片输出目录")
    parser.add_argument("--clip-spec", default=None, help='手动切片规格，如 "15:05+15,46:51+35"')
    parser.add_argument("--clip-from-jsonl", type=Path, default=None, help="按 segments.jsonl 匹配正则自动切片")
    parser.add_argument("--clip-query", default=None, help="配合 --clip-from-jsonl 使用的正则查询")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    speaker_map = parse_speaker_map(args.speaker_map)

    if args.clip_audio:
        plans: list[dict[str, Any]] = []
        if args.clip_spec:
            plans.extend(plan_clips_from_spec(args.clip_spec))
        if args.clip_from_jsonl and args.clip_query:
            segs = [
                json.loads(line)
                for line in args.clip_from_jsonl.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            plans.extend(plan_clips_from_jsonl(segs, args.clip_query))
        if not plans:
            if args.clip_from_jsonl and args.clip_query:
                print("[]")
                return 0
            raise SystemExit("切片模式请提供 --clip-spec，或同时提供 --clip-from-jsonl 与 --clip-query")
        clips = extract_audio_clips(args.clip_audio, args.clip_out, plans)
        print(json.dumps(clips, ensure_ascii=False, indent=2))
        return 0

    if not args.output_dir:
        raise SystemExit("请提供 --output-dir（仅切片复听模式可省略）")

    if args.from_raw:
        meta = json.loads(args.from_raw.read_text(encoding="utf-8"))
        asr_path = Path(str(args.from_raw).replace(".meta.json", ".asr.json"))
        if not asr_path.is_file():
            raise SystemExit(f"缺少对应的 ASR 原始文件: {asr_path}")
        asr_json = json.loads(asr_path.read_text(encoding="utf-8"))
        diarize_path = Path(str(args.from_raw).replace(".meta.json", ".diarization.json"))
        diarize_json = json.loads(diarize_path.read_text(encoding="utf-8")) if diarize_path.is_file() else None
        audio_path = Path(meta["audio_path"]) if meta.get("audio_path") else None
        paths = write_all_outputs(
            meta=meta,
            asr_json=asr_json,
            output_dir=args.output_dir,
            audio_path=audio_path,
            speaker_map=speaker_map,
            diarize_json=diarize_json,
            speaker_count=args.speaker_count,
            overwrite_top=not args.no_overwrite_top,
        )
        print(json.dumps({k: str(v) for k, v in paths.items()}, ensure_ascii=False, indent=2))
        return 0

    if not args.url:
        raise SystemExit("请提供小宇宙单集链接，或使用 --from-raw 重渲染")

    load_env(args.env_file)
    if not os.environ.get("DASHSCOPE_API_KEY") and not os.environ.get("VOLC_SPEECH_API_KEY"):
        raise SystemExit("请至少配置 DASHSCOPE_API_KEY 或 VOLC_SPEECH_API_KEY 环境变量（或通过 --env-file 加载）")
    inline_vocab = load_vocab_file(args.vocab_file)

    meta = fetch_episode_meta(args.url)
    print(
        f"[元数据] {meta['podcast_title']} | {meta['title']} | {meta['published_date']} | {format_clock(meta['duration_seconds'])}",
        file=sys.stderr,
    )

    audio_path: Path | None = None
    if not args.skip_download:
        ext = Path(urllib.parse.urlparse(meta["audio_url"]).path).suffix or ".m4a"
        audio_filename = f"{meta['published_date']}-{sanitize_filename(meta['title'])}{ext}"
        audio_path = args.audio_dir / meta["eid"] / audio_filename
        download_audio(meta["audio_url"], audio_path, force=args.force_download)
        probed = probe_audio_duration(audio_path)
        if probed is not None:
            meta["probed_duration_seconds"] = round(probed, 2)
            print(f"[音频] ffprobe 时长: {format_clock(probed)} ({probed:.1f}s)", file=sys.stderr)

    shownotes_brief = (meta.get("shownotes_markdown") or "")[:600].replace("\n", " ")
    context_text = (
        f"这是播客《{meta['podcast_title']}》的单集《{meta['title']}》。"
        f"节目简介：{shownotes_brief}。"
        "请准确保留中文口语和英文产品名、人名、模型名。"
    )

    diarize_json: dict[str, Any] | None = None
    diarize_model = ""

    if args.backend:
        used_model, asr_json = run_with_fallback(
            models=[args.backend],
            audio_url=meta["audio_url"],
            diarize=args.diarize,
            speaker_count=args.speaker_count,
            language_hints=["zh", "en"],
            context_text=context_text,
            vocabulary_id=args.vocabulary_id,
            inline_vocab=inline_vocab,
            volc_resource_id=args.volc_resource_id,
        )
    elif not args.diarize:
        text_models = [m.strip() for m in args.text_fallback.split(",") if m.strip()]
        used_model, asr_json = run_with_fallback(
            models=text_models,
            audio_url=meta["audio_url"],
            diarize=False,
            speaker_count=None,
            language_hints=["zh", "en"],
            context_text=context_text,
            vocabulary_id=args.vocabulary_id,
            inline_vocab=inline_vocab,
            volc_resource_id=args.volc_resource_id,
        )
    else:
        # Dual-track parallel mode: high-accuracy text track + clean diarization track
        text_models = [m.strip() for m in args.text_fallback.split(",") if m.strip()]
        diarize_models = [m.strip() for m in args.diarize_fallback.split(",") if m.strip()]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_text = pool.submit(
                run_with_fallback,
                text_models,
                meta["audio_url"],
                False,
                None,
                ["zh", "en"],
                context_text,
                args.vocabulary_id,
                inline_vocab,
                args.volc_resource_id,
            )
            f_diar = pool.submit(
                run_with_fallback,
                diarize_models,
                meta["audio_url"],
                True,
                args.speaker_count,
                ["zh", "en"],
                None,
                args.vocabulary_id,
                None,
                args.volc_resource_id,
            )
            used_model, asr_json = f_text.result()
            try:
                diarize_model, diarize_json = f_diar.result()
            except Exception as exc:
                print(f"[ASR] 说话人分离轨全部不可用，退回纯文字轨: {exc}", file=sys.stderr)
                diarize_model, diarize_json = "", None

    meta["asr_model"] = used_model
    meta["diarize_model"] = diarize_model

    paths = write_all_outputs(
        meta=meta,
        asr_json=asr_json,
        output_dir=args.output_dir,
        audio_path=audio_path,
        speaker_map=speaker_map,
        diarize_json=diarize_json,
        speaker_count=args.speaker_count,
        overwrite_top=True,
    )
    print(json.dumps({k: str(v) for k, v in paths.items()}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
