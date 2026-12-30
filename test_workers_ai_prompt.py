"""Unit tests for Workers AI exhibition-gift initial_prompt and zero-GPU fallback."""

import asyncio
import io
import os
import unittest
from unittest.mock import MagicMock, patch

import httpx

import gift_alert
import local_asr
import workers_ai_check


class _FakePipe:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._idx = 0

    def read(self, _n):
        if self._idx >= len(self._chunks):
            return b""
        data = self._chunks[self._idx]
        self._idx += 1
        return data


class _FakeFF:
    def __init__(self, chunks):
        self.stdout = _FakePipe(chunks)

    def kill(self):
        pass

    def wait(self):
        return 0


class TestWorkersAIPrompt(unittest.TestCase):
    def test_default_prompt_contains_core_words_and_bounds(self):
        prompt = workers_ai_check.build_initial_prompt()
        self.assertLessEqual(len(prompt), 180)
        self.assertTrue(prompt.endswith("。"))
        self.assertIn("SPICA", prompt)
        self.assertIn("斯派克", prompt)
        for w in gift_alert.GIFTS.values():
            self.assertIn(w, prompt)
        for w in gift_alert.GIFT_WORDS:
            self.assertIn(w, prompt)

    def test_exhibition_prioritizes_unlit_deduplicates_and_truncates_cleanly(self):
        hall = {
            gift_alert.HallGift("已点亮大火箭", 9001, 1000): (True, 1, 1),
            gift_alert.HallGift("小心心", 463, 1): (False, 0, 10),
            gift_alert.HallGift("礼花筒", 6001, 199): (False, 0, 5),
            gift_alert.HallGift("新年烟火星辰", 6002, 520): (False, 0, 2),
        }
        # Add many long gift names to force truncation
        for i in range(35):
            hall[gift_alert.HallGift(f"超长测试展馆礼物编号{i:02d}", 10000 + i, 2000 + i)] = (True, 1, 1)

        prompt = workers_ai_check.build_initial_prompt(gift_exhibition=hall, max_chars=180)
        self.assertLessEqual(len(prompt), 180)
        self.assertTrue(prompt.endswith("。"))
        # Unlit gifts must appear before lit gift
        self.assertIn("礼花筒", prompt)
        self.assertIn("新年烟火星辰", prompt)
        self.assertEqual(prompt.count("小心心"), 1)
        if "已点亮大火箭" in prompt:
            self.assertLess(prompt.index("礼花筒"), prompt.index("已点亮大火箭"))
        # No partial/cut gift names
        body = prompt.split("常见礼物：", 1)[1].rstrip("。")
        valid_names = set(gift_alert.GIFTS.values()) | set(gift_alert.GIFT_WORDS) | {g.name for g in hall}
        for token in body.split("、"):
            self.assertIn(token, valid_names)

    def test_cloud_and_review_pcm_forward_exhibition_prompt(self):
        captured = {}

        def fake_post(path, json=None):
            captured["path"] = path
            captured["payload"] = json
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status.return_value = None
            resp.json.return_value = {"success": True, "result": {"text": "你好 SPICA"}}
            return resp

        fake_client = MagicMock()
        fake_client.post.side_effect = fake_post
        hall = {gift_alert.HallGift("礼花筒", 6001, 199): (False, 0, 5)}

        with patch.object(workers_ai_check, "connect", return_value=(fake_client, "accounts/x/ai/run/m")):
            text = workers_ai_check.review_pcm(b"\x00\x00" * 1600, gift_exhibition=hall)

        self.assertEqual(text, "你好 SPICA")
        self.assertIn("initial_prompt", captured["payload"])
        self.assertIn("礼花筒", captured["payload"]["initial_prompt"])
        self.assertIn("SPICA", captured["payload"]["initial_prompt"])

    def test_gemini_fallback_prefers_workers_ai_then_demotes_on_429(self):
        hall = {gift_alert.HallGift("礼花筒", 6001, 199): (False, 0, 5)}
        calls = []

        async def fake_transcribe(_pipe, _emit, on_ready=None):
            return False

        async def fake_reconnect(_pipe, _emit, _ready, _resume):
            await asyncio.sleep(10)
            return True

        def fake_review_ok(raw, *, gift_exhibition=None, initial_prompt=None):
            calls.append(("review", gift_exhibition))
            return "你好 SPICA"

        def fake_phrases(_pipe):
            yield b"\x01\x00" * 8000
            yield b"\x01\x00" * 8000

        async def run_online_fallback():
            with (
                patch.dict(os.environ, {"ZHIBO_ASR": "gemini", "WORKERS_AI_ENABLED": "true"}, clear=False),
                patch("gemini_live.transcribe", side_effect=fake_transcribe),
                patch("gemini_live.reconnect", side_effect=fake_reconnect),
                patch.object(workers_ai_check, "connect", return_value=(MagicMock(), "p")),
                patch.object(workers_ai_check, "review_pcm", side_effect=fake_review_ok),
                patch.object(local_asr, "phrases", side_effect=fake_phrases),
                patch.object(local_asr, "serial_recognize", side_effect=AssertionError("should not touch local GPU")),
            ):
                handled = []

                async def handle(txt):
                    handled.append(txt)

                with self.assertRaises(ConnectionError):
                    await local_asr.stream(
                        _FakeFF([]),
                        handle,
                        lambda t: "exact" if "SPICA" in t else None,
                        label="[test]",
                        gift_exhibition=hall,
                    )
                return handled

        handled = asyncio.run(run_online_fallback())
        self.assertGreaterEqual(len(calls), 1)
        self.assertEqual(calls[0][1], hall)
        self.assertIn("你好 SPICA", handled)

        # Now verify HTTP 429 demotes back to local fallback
        local_calls = []

        def fake_review_429(raw, *, gift_exhibition=None, initial_prompt=None):
            req = httpx.Request("POST", "https://api.cloudflare.com/test")
            resp = httpx.Response(429, request=req)
            raise httpx.HTTPStatusError("rate limited", request=req, response=resp)

        def fake_local(raw):
            local_calls.append(raw)
            return "SPICA 本地兜底"

        def fake_phrases_three(_pipe):
            yield b"\x01\x00" * 8000
            yield b"\x02\x00" * 8000
            yield b"\x03\x00" * 8000

        async def run_demotion():
            with (
                patch.dict(os.environ, {"ZHIBO_ASR": "gemini", "WORKERS_AI_ENABLED": "true"}, clear=False),
                patch("gemini_live.transcribe", side_effect=fake_transcribe),
                patch("gemini_live.reconnect", side_effect=fake_reconnect),
                patch.object(workers_ai_check, "connect", return_value=(MagicMock(), "p")),
                patch.object(workers_ai_check, "review_pcm", side_effect=fake_review_429),
                patch.object(local_asr, "phrases", side_effect=fake_phrases_three),
                patch.object(local_asr, "serial_recognize", side_effect=fake_local),
            ):
                async def handle(_txt):
                    pass

                with self.assertRaises(ConnectionError):
                    await local_asr.stream(
                        _FakeFF([]),
                        handle,
                        lambda t: "exact" if "SPICA" in t else None,
                        label="[test]",
                        gift_exhibition=hall,
                    )

        asyncio.run(run_demotion())
        self.assertGreaterEqual(len(local_calls), 1)

    def test_no_gpu_prepare_and_no_local_demotion(self):
        with (
            patch.dict(os.environ, {"ZHIBO_NO_GPU": "true", "ZHIBO_ASR": "local"}, clear=False),
            self.assertRaises(RuntimeError),
        ):
            local_asr.prepare()

        with (
            patch.dict(os.environ, {"ZHIBO_NO_GPU": "true", "ZHIBO_ASR": "dual"}, clear=False),
            self.assertRaises(RuntimeError),
        ):
            local_asr.prepare()

        with (
            patch.dict(os.environ, {"ZHIBO_NO_GPU": "true", "ZHIBO_ASR": "gemini"}, clear=False),
            patch.object(local_asr, "gpu", side_effect=AssertionError("no_gpu must not load GPU")),
        ):
            local_asr.prepare()

        hall = {gift_alert.HallGift("礼花筒", 6001, 199): (False, 0, 5)}

        async def fake_transcribe(_pipe, _emit, on_ready=None):
            return False

        async def fake_reconnect(_pipe, _emit, _ready, _resume):
            await asyncio.sleep(10)
            return True

        def fake_review_429(raw, *, gift_exhibition=None, initial_prompt=None):
            req = httpx.Request("POST", "https://api.cloudflare.com/test")
            resp = httpx.Response(429, request=req)
            raise httpx.HTTPStatusError("rate limited", request=req, response=resp)

        def fake_phrases_three(_pipe):
            yield b"\x01\x00" * 8000
            yield b"\x02\x00" * 8000
            yield b"\x03\x00" * 8000

        async def run_nogpu_429():
            with (
                patch.dict(
                    os.environ,
                    {"ZHIBO_NO_GPU": "true", "ZHIBO_ASR": "gemini", "WORKERS_AI_ENABLED": "true"},
                    clear=False,
                ),
                patch("gemini_live.transcribe", side_effect=fake_transcribe),
                patch("gemini_live.reconnect", side_effect=fake_reconnect),
                patch.object(workers_ai_check, "connect", return_value=(MagicMock(), "p")),
                patch.object(workers_ai_check, "review_pcm", side_effect=fake_review_429),
                patch.object(local_asr, "phrases", side_effect=fake_phrases_three),
                patch.object(local_asr, "serial_recognize", side_effect=AssertionError("no_gpu must never call local GPU")),
            ):
                async def handle(_txt):
                    pass

                with self.assertRaises(ConnectionError):
                    await local_asr.stream(
                        _FakeFF([]),
                        handle,
                        lambda t: "exact" if "SPICA" in t else None,
                        label="[nogpu-test]",
                        gift_exhibition=hall,
                    )

        asyncio.run(run_nogpu_429())

    def test_default_headless_platform_rules(self):
        import douyin_interact

        with patch.dict(os.environ, {"ZHIBO_HEADLESS": "true"}, clear=False):
            self.assertTrue(douyin_interact._default_headless())
        with patch.dict(os.environ, {"ZHIBO_HEADLESS": "false"}, clear=False):
            self.assertFalse(douyin_interact._default_headless())
        clean_env = {"ZHIBO_HEADLESS": "", "DISPLAY": "", "WAYLAND_DISPLAY": ""}
        with patch.dict(os.environ, clean_env, clear=False), patch("sys.platform", "linux"):
            self.assertTrue(douyin_interact._default_headless())
        with patch.dict(os.environ, clean_env, clear=False), patch("sys.platform", "darwin"):
            self.assertFalse(douyin_interact._default_headless())
        with patch.dict(os.environ, clean_env, clear=False), patch("sys.platform", "win32"):
            self.assertFalse(douyin_interact._default_headless())


if __name__ == "__main__":
    unittest.main()
