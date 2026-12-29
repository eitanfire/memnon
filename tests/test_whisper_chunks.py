"""Chunked whisper.cpp helpers (src/whisper_chunks.py) used by src/transcribe.sh."""
import json
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import whisper_chunks as wc  # noqa: E402


def _wav(path: Path, seconds: float) -> None:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\0\0" * int(16000 * seconds))


def _segment(start_ms, end_ms, text):
    return {
        "timestamps": {"from": wc._timestamp(start_ms), "to": wc._timestamp(end_ms)},
        "offsets": {"from": start_ms, "to": end_ms},
        "text": text,
        "tokens": [{"text": text.split()[0], "offsets": {"from": start_ms, "to": start_ms + 200}}],
    }


class BadLineRatioTests(unittest.TestCase):
    def test_clean_transcript(self):
        self.assertEqual(wc.bad_line_ratio("We met about the unit.\nThe field trip moves to Thursday.\n"), 0.0)

    def test_inaudible_lines(self):
        text = "Hello there.\n[INAUDIBLE]\n[inaudible]\nAnd then the plan.\n"
        self.assertEqual(wc.bad_line_ratio(text), 0.5)

    def test_repeated_and_self_looping_lines(self):
        text = "I can.\nI can.\nI can. I can. I can. I can.\nA real sentence here.\n"
        self.assertEqual(wc.bad_line_ratio(text), 0.5)

    def test_empty(self):
        self.assertEqual(wc.bad_line_ratio(""), 0.0)


class MergeTests(unittest.TestCase):
    def test_offsets_and_timestamps_shift_by_chunk_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            chunks = []
            for i, (seconds, segments) in enumerate([
                (300.0, [_segment(0, 4000, "first chunk start"), _segment(295000, 300000, "first chunk end")]),
                (120.5, [_segment(1000, 3000, "second chunk")]),
            ]):
                prefix = tmp / f"chunk-{i:03d}"
                _wav(Path(f"{prefix}.wav"), seconds)
                Path(f"{prefix}.txt").write_text("\n".join(s["text"] for s in segments) + "\n")
                Path(f"{prefix}.json").write_text(json.dumps({"model": {"type": "base"}, "transcription": segments}))
                chunks.append((str(prefix), f"{prefix}.wav"))

            result = subprocess.run(
                [sys.executable, str(ROOT / "src" / "whisper_chunks.py"), "merge", str(tmp / "out"),
                 *[part for pair in chunks for part in pair]],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            merged = json.loads((tmp / "out.json").read_text())
            self.assertEqual(merged["model"], {"type": "base"})
            last = merged["transcription"][-1]
            self.assertEqual(last["offsets"], {"from": 301000, "to": 303000})
            self.assertEqual(last["timestamps"], {"from": "00:05:01,000", "to": "00:05:03,000"})
            self.assertEqual(last["tokens"][0]["offsets"]["from"], 301000)
            self.assertEqual(merged["transcription"][0]["offsets"]["from"], 0)
            self.assertEqual(
                (tmp / "out.txt").read_text(),
                "first chunk start\nfirst chunk end\nsecond chunk\n",
            )

    def test_merged_chunks_align_to_speaker_turns_past_the_first_chunk(self):
        """Diarization reads the merged JSON: a word in chunk 2 must land at
        its absolute time and get the speaker talking then."""
        import diarization as dz

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            chunks = []
            for i, (seconds, segments) in enumerate([
                (300.0, [_segment(1000, 3000, "hello there")]),
                (60.0, [_segment(2000, 4000, "goodbye now")]),
            ]):
                prefix = tmp / f"chunk-{i:03d}"
                _wav(Path(f"{prefix}.wav"), seconds)
                Path(f"{prefix}.txt").write_text("\n".join(s["text"] for s in segments) + "\n")
                Path(f"{prefix}.json").write_text(json.dumps({"transcription": segments}))
                chunks.append((str(prefix), f"{prefix}.wav"))
            wc.merge(str(tmp / "out"), chunks)

            words = dz.whisper_segments(tmp / "out.json")
            self.assertEqual([(w["text"], w["start"]) for w in words], [("hello", 1.0), ("goodbye", 302.0)])
            turns = [
                {"start": 0.0, "end": 299.0, "speaker": "A"},
                {"start": 299.0, "end": 360.0, "speaker": "B"},
            ]
            self.assertEqual([w["speaker"] for w in dz.assign_speakers(words, turns)], ["A", "B"])

    def test_bad_ratio_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.txt"
            path.write_text("[INAUDIBLE]\nfine line\n")
            out = subprocess.run([sys.executable, str(ROOT / "src" / "whisper_chunks.py"), "bad-ratio", str(path)],
                                 capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(out, "0.500")

    def test_transcribe_sh_uses_max_context_and_chunks(self):
        script = (ROOT / "src" / "transcribe.sh").read_text()
        self.assertIn('-mc "$MAX_CONTEXT"', script)
        self.assertIn("-segment_time", script)
        self.assertIn("whisper_chunks.py", script)
        self.assertEqual(subprocess.run(["bash", "-n", str(ROOT / "src" / "transcribe.sh")]).returncode, 0)


if __name__ == "__main__":
    unittest.main()
