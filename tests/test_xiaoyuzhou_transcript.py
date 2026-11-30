import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import xiaoyuzhou_transcript as xyt  # noqa: E402


SAMPLE_HTML = """
<html><body>
<script id="__NEXT_DATA__" type="application/json">
{
  "props": {
    "pageProps": {
      "episode": {
        "eid": "6b07e403d234c4df1007d91e",
        "title": "佛经倒着读，遍地是需求｜对谈 Raphael AI 创始人刘小排",
        "duration": 4341,
        "pubDate": "2026-11-28T13:00:00.000Z",
        "enclosure": {"url": "https://media.xyzcdn.net/test/audio.m4a"},
        "podcast": {"pid": "p1", "title": "42章经", "author": "KaiQu"},
        "shownotes": "<p><strong>【时光机】</strong></p><ul><li><p><a class=\\"timestamp\\" data-timestamp=\\"278\\">04:38</a> 应用创业者怎么就这么难？</p></li></ul>"
      }
    }
  }
}
</script>
</body></html>
"""

SAMPLE_QWEN_ASR = {
    "transcripts": [
        {
            "sentences": [
                {"begin_time": 1000, "end_time": 4200, "text": "欢迎来到42章经。"},
                {"begin_time": 4500, "end_time": 9000, "text": "大家好，我是刘小排，做了 Raphael AI。"},
                {"begin_time": 9200, "end_time": 12000, "text": "今天聊聊 Liblib 和 Cursor。"},
            ]
        }
    ]
}

SAMPLE_VOLC_DIARIZE = {
    "result": {
        "utterances": [
            {"start_time": 900, "end_time": 4300, "text": "欢迎来到42章经", "additions": {"speaker": "1"}},
            {"start_time": 4400, "end_time": 9100, "text": "大家好我是刘小排", "additions": {"speaker": "2"}},
            # Simulated short bleep noise speaker ID "3" that should be filtered when speaker_count=2
            {"start_time": 6000, "end_time": 6200, "text": "皮卡皮", "additions": {"speaker": "3"}},
            {"start_time": 9150, "end_time": 12100, "text": "今天聊聊", "additions": {"speaker": "1"}},
        ]
    }
}


class XiaoyuzhouTranscriptTest(unittest.TestCase):
    def test_extract_eid(self) -> None:
        self.assertEqual(
            xyt.extract_eid("https://www.xiaoyuzhoufm.com/episode/6b07e403d234c4df1007d91e?s=abc"),
            "6b07e403d234c4df1007d91e",
        )
        self.assertEqual(xyt.extract_eid("6b07e403d234c4df1007d91e"), "6b07e403d234c4df1007d91e")

    def test_parse_episode_html_and_shownotes(self) -> None:
        meta = xyt.parse_episode_html(SAMPLE_HTML, "https://www.xiaoyuzhoufm.com/episode/6b07e403d234c4df1007d91e")
        self.assertEqual(meta["eid"], "6b07e403d234c4df1007d91e")
        self.assertEqual(meta["podcast_title"], "42章经")
        self.assertEqual(meta["published_date"], "2026-11-28")
        self.assertEqual(meta["audio_url"], "https://media.xyzcdn.net/test/audio.m4a")
        self.assertIn("- 04:38  应用创业者怎么就这么难？", meta["shownotes_markdown"])

    def test_dual_track_alignment_and_noise_filter(self) -> None:
        segs = xyt.normalize_segments(
            asr_json=SAMPLE_QWEN_ASR,
            speaker_map={"0": "曲凯", "1": "刘小排"},
            diarize_json=SAMPLE_VOLC_DIARIZE,
            speaker_count=2,
        )
        self.assertEqual(len(segs), 3)
        self.assertEqual([s["speaker"] for s in segs], ["曲凯", "刘小排", "曲凯"])
        # High-accuracy text from Qwen is preserved
        self.assertIn("Raphael AI", segs[1]["text"])
        self.assertIn("Liblib 和 Cursor", segs[2]["text"])

    def test_write_all_outputs_dual_track(self) -> None:
        meta = xyt.parse_episode_html(SAMPLE_HTML, "https://www.xiaoyuzhoufm.com/episode/6b07e403d234c4df1007d91e")
        meta["asr_model"] = "qwen-audio-3.0-asr-flash-filetrans"
        meta["diarize_model"] = "volc-seedasr-2.0"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "notes_dir"
            audio_file = root / ".xiaoyuzhou-audio" / meta["eid"] / "ep.m4a"
            audio_file.parent.mkdir(parents=True, exist_ok=True)
            audio_file.write_bytes(b"fake")

            paths = xyt.write_all_outputs(
                meta=meta,
                asr_json=SAMPLE_QWEN_ASR,
                output_dir=out_dir,
                audio_path=audio_file,
                speaker_map={"0": "曲凯", "1": "刘小排"},
                diarize_json=SAMPLE_VOLC_DIARIZE,
                speaker_count=2,
            )
            self.assertTrue(paths["top_md"].is_file())
            self.assertTrue(paths["diarization_json"].is_file())
            self.assertTrue(paths["speaker_md"].is_file())
            self.assertTrue(paths["segments_vtt"].is_file())

            speaker_text = paths["speaker_md"].read_text(encoding="utf-8")
            self.assertIn("## 曲凯", speaker_text)
            self.assertIn("## 刘小排", speaker_text)
            self.assertIn("qwen-audio-3.0-asr-flash-filetrans + volc-seedasr-2.0", speaker_text)

            manifest = json.loads(paths["manifest"].read_text(encoding="utf-8"))
            self.assertEqual(manifest[0]["diarize_model"], "volc-seedasr-2.0")

    def test_payload_builders(self) -> None:
        p_fun = xyt.build_dashscope_payload(
            model="fun-asr",
            audio_url="https://example.com/a.m4a",
            diarize=True,
            speaker_count=2,
            language_hints=["zh", "en"],
            vocabulary_id="vocab-123",
        )
        self.assertEqual(p_fun["parameters"]["vocabulary_id"], "vocab-123")

        p_qwen = xyt.build_dashscope_payload(
            model="qwen-audio-3.0-asr-flash-filetrans",
            audio_url="https://example.com/a.m4a",
            diarize=False,
            speaker_count=None,
            language_hints=["zh", "en"],
            inline_vocab={"Citely": 5},
        )
        self.assertEqual(p_qwen["parameters"]["vocabulary"], {"Citely": 5})

        p_volc = xyt.build_volc_payload("https://example.com/a.m4a", diarize=True)
        self.assertEqual(p_volc["audio"]["format"], "m4a")
        self.assertTrue(p_volc["request"]["enable_speaker_info"])
        self.assertTrue(p_volc["request"]["show_utterances"])

    def test_clip_planning(self) -> None:
        plans = xyt.plan_clips_from_spec("15:05+15,01:01:10-01:01:27")
        self.assertEqual(len(plans), 2)
        self.assertEqual(plans[0]["start_seconds"], 905.0)
        self.assertEqual(plans[1]["duration_seconds"], 17.0)

        segs = [
            {"start_seconds": 100.0, "end_seconds": 105.0, "text": "叫赛特里"},
            {"start_seconds": 112.0, "end_seconds": 116.0, "text": "赛特里挺好用"},
            {"start_seconds": 500.0, "end_seconds": 504.0, "text": "海外的科色"},
        ]
        hit_plans = xyt.plan_clips_from_jsonl(segs, r"赛特里|科色")
        self.assertEqual(len(hit_plans), 2)
        self.assertEqual(hit_plans[0]["start_seconds"], 97.0)


if __name__ == "__main__":
    unittest.main()
