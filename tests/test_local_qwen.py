import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import httpx
import unittest
from unittest.mock import AsyncMock, Mock, patch

from local_qwen import (
    BASE_CONTEXT, LINUX_BIN_SHA, MAX_CONTEXT, REQUEST, LocalQwen, RepeatingOutput, check_repetition, runtime_installed,
)
from llama_loopback import listening_port


TITLE = {"type": "object", "properties": {"title": {"type": "string"}}}


class RuntimeTests(unittest.TestCase):
    def test_default_linux_binary_requires_the_pinned_install_receipt(self):
        with TemporaryDirectory() as folder:
            server = Path(folder) / "llama-server"
            server.touch()
            with patch("local_qwen.SERVER", server), patch("local_qwen.SERVER_OVERRIDE", None), patch("sys.platform", "linux"):
                self.assertFalse(runtime_installed())
                receipt = server.with_name(".verified")
                receipt.write_text("older runtime")
                self.assertFalse(runtime_installed())
                receipt.write_text(LINUX_BIN_SHA + "\n")
                self.assertTrue(runtime_installed())


class WorkerAddressTests(unittest.IsolatedAsyncioTestCase):
    async def test_accepts_only_the_worker_loopback_address_and_a_valid_port(self):
        output = asyncio.StreamReader()
        output.feed_data(b"srv: listening on http://0.0.0.0:9000\nsrv: listening on http://127.0.0.1:99999\n")
        output.feed_data(b"srv: listening on http://127.0.0.1:43651\r\n")
        output.feed_eof()
        self.assertEqual(await listening_port(output), 43651)
        with self.assertRaisesRegex(RuntimeError, "before opening"):
            await listening_port(output)


class StructuredProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_phrase_loop_closes_stream_before_preview_and_retries_within_original_budget(self):
        model = object.__new__(LocalQwen)
        schema = {"type": "object", "properties": {"section": {"type": "object", "properties": {
            "detail": {"type": "string"},
        }}}}
        attempts, closed, snapshots = [], [], []

        async def generate(messages, **kwargs):
            attempt = len(attempts)
            attempts.append((messages[-1]["content"], kwargs))
            try:
                if attempt == 0:
                    yield '{"section":{"detail":"The speaker compared the products, '
                    for _ in range(3):
                        yield 'like Kool-Aid, '
                    self.fail("The repetitive stream was allowed to continue.")
                yield '{"section":{"detail":"The speaker discussed two competing products."}}'
            finally:
                closed.append(attempt)

        model.generate = generate
        with patch("writing_cache.recall", return_value=None), patch("writing_cache.remember") as save:
            result = await model.structured("Overview", {}, schema, limit=3600, on_partial=snapshots.append)

        self.assertEqual(closed, [0, 1])
        self.assertEqual([kwargs["limit"] for _, kwargs in attempts], [3600, 3600])
        self.assertGreater(REQUEST["dry_multiplier"], 0)
        self.assertGreater(REQUEST["dry_penalty_last_n"], 0)
        self.assertGreater(attempts[1][1]["sampling"]["dry_multiplier"], REQUEST["dry_multiplier"])
        self.assertNotEqual(attempts[1][1]["sampling"]["seed"], REQUEST["seed"])
        self.assertIn("repeating", attempts[1][0])
        self.assertFalse(any("Kool-Aid" in str(snapshot) for snapshot in snapshots))
        self.assertEqual(snapshots[1], {})
        self.assertEqual(snapshots[-1], result)
        save.assert_called_once()
        self.assertEqual(save.call_args.args[1], result)

    async def test_repeated_cached_and_fresh_text_is_rejected_even_without_a_preview(self):
        model = object.__new__(LocalQwen)
        looping = {"title": "同じ説明が続く。" * 6}
        closed = []

        async def generate(*args, **kwargs):
            try:
                yield json.dumps(looping, ensure_ascii=False)
                self.fail("The repetitive stream was allowed to continue.")
            finally:
                closed.append(True)

        model.generate = generate
        with (patch("writing_cache.recall", return_value=looping), patch("writing_cache.forget") as forget,
              patch("writing_cache.remember") as save):
            with self.assertRaisesRegex(RepeatingOutput, "repeating"):
                await model.structured("Title", {}, TITLE)
        forget.assert_called_once()
        save.assert_not_called()
        self.assertEqual(closed, [True, True])

    def test_repetition_detector_handles_short_and_multilingual_loops_without_false_positives(self):
        schema = {"type": "object", "properties": {
            "evidence": {"type": "string", "enum": ["like Kool-Aid, like Kool-Aid, like Kool-Aid."]},
            "detail": {"type": "string"},
        }}
        for looping in (
            "The speaker compared products, like Kool-Aid, like Kool-Aid, like Kool-Aid.",
            "It felt like Kool-Aid, Kool-Aid, Kool-Aid.",
            "يتحدث عن سالي، أن سالي لديه فكرة جديدة، وهي أن سالي لديه فكرة جديدة، وهي أن سالي لديه فكرة جديدة.",
            "同じです。" * 4,
            "هذا مهم، هذا مهم، هذا مهم، هذا مهم.",
        ):
            with self.subTest(looping=looping), self.assertRaises(RepeatingOutput):
                check_repetition({"detail": looping}, schema)

        for valid in (
            {"evidence": "like Kool-Aid, like Kool-Aid, like Kool-Aid.", "detail": "The speaker compared two products."},
            {"detail": "The team said it was very, very, very important to finish before 1,000,000,000 units."},
            {"detail": "The speaker compared the rollout to Kool-Aid, like Kool-Aid in earlier launches."},
        ):
            with self.subTest(valid=valid):
                check_repetition(valid, schema)

    async def test_non_repeating_retry_failure_does_not_misreport_repetition(self):
        model = object.__new__(LocalQwen)
        attempts = 0

        async def generate(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                yield '{"title":"like Kool-Aid, '
                yield 'like Kool-Aid, '
                yield 'like Kool-Aid, '
                self.fail("The repetitive stream was allowed to continue.")
            yield '{"title":"Valid non-repeating text"}'

        model.generate = generate
        with patch("writing_cache.recall", return_value=None), patch("writing_cache.remember") as save:
            with self.assertRaises(ValueError) as ctx:
                await model.structured("Title", {}, TITLE, validate=lambda _: (_ for _ in ()).throw(ValueError("wrong language")))
        self.assertNotIsInstance(ctx.exception, RepeatingOutput)
        save.assert_not_called()

    async def test_unfinished_strings_stream_and_only_valid_results_are_cached(self):
        snapshots = []
        model = object.__new__(LocalQwen)
        with patch("writing_cache.recall", return_value=None), patch("writing_cache.remember") as save:
            async def generate(*args, **kwargs):
                yield '{"title": "مع'
                self.assertEqual(snapshots, [{"title": "مع"}])
                save.assert_not_called()
                await asyncio.sleep(0.07)
                yield 'رض'
                self.assertEqual(snapshots[-1], {"title": "معرض"})
                save.assert_not_called()
                yield ' الميناء"}'

            model.generate = generate
            result = await model.structured("Title", {}, TITLE, on_partial=snapshots.append)
            self.assertEqual(result, {"title": "معرض الميناء"})
            self.assertEqual(result, snapshots[-1])
            self.assertEqual(save.call_args.args[1], result)
            save.assert_called_once()

    async def test_retry_clears_previous_partial_and_hits_deliver_only_the_valid_result(self):
        model = object.__new__(LocalQwen)
        attempts = iter(['{"title":"Wrong', '{"title":"Correct"}'])
        snapshots = []

        async def generate(*args, **kwargs):
            yield next(attempts)

        model.generate = generate
        with patch("writing_cache.recall", return_value=None), patch("writing_cache.remember") as save:
            result = await model.structured("Title", {}, TITLE, on_partial=snapshots.append)
            self.assertEqual(snapshots[:2], [{"title": "Wrong"}, {}])
            self.assertEqual(snapshots[-1], {"title": "Correct"})
            save.assert_called_once()

        snapshots.clear()
        with patch("writing_cache.recall", return_value=result), patch("writing_cache.remember") as save:
            self.assertEqual(await model.structured("Title", {}, TITLE, on_partial=snapshots.append), result)
            self.assertEqual(snapshots, [result])
            save.assert_not_called()

    async def test_structured_stream_requires_normal_stop_even_for_parseable_json(self):
        for first_stop in ("length", None):
            with self.subTest(first_stop=first_stop):
                budgets = []
                def respond(request):
                    budgets.append(json.loads(request.content)["max_tokens"])
                    first = len(budgets) == 1
                    item = {"delta": {"content": json.dumps({"title": "Cut short" if first else "Full result"})},
                            "finish_reason": first_stop if first else "stop"}
                    sse = "data: " + json.dumps({"choices": [item]}) + "\n\ndata: [DONE]\n\n"
                    return httpx.Response(200, text=sse)
                async with httpx.AsyncClient(base_url="http://localhost", transport=httpx.MockTransport(respond)) as http:
                    model = object.__new__(LocalQwen)
                    model.http = http
                    with patch("writing_cache.recall", return_value=None), patch("writing_cache.remember") as save:
                        result = await model.structured("Title", {}, TITLE, limit=3000)
                self.assertEqual(result, {"title": "Full result"})
                self.assertEqual(budgets, [3000, 4024])
                save.assert_called_once()
                self.assertEqual(save.call_args.args[1], result)

    async def test_terminal_error_clears_draft_without_caching(self):
        async def generate(*args, **kwargs):
            yield '{"title":"unfinished'

        model = object.__new__(LocalQwen)
        model.generate = generate
        snapshots = []
        with patch("writing_cache.recall", return_value=None), patch("writing_cache.remember") as save:
            with self.assertRaises(ValueError):
                await model.structured("Title", {}, TITLE, on_partial=snapshots.append)
            self.assertEqual(snapshots[-1], {})
            save.assert_not_called()

    async def test_worker_disconnect_during_stream_clears_draft_and_restarts_once(self):
        for recover in (True, False):
            with self.subTest(recover=recover):
                model = object.__new__(LocalQwen)
                model.context_size = BASE_CONTEXT
                model.stop_process = AsyncMock()
                model.ready = AsyncMock()
                snapshots, attempts = [], []

                async def generate(messages, **kwargs):
                    attempts.append(messages[-1]["content"])
                    if len(attempts) == 1 or not recover:
                        yield '{"title":"unfinished'
                        raise httpx.RemoteProtocolError("Worker exited")
                    yield '{"title":"Complete result"}'

                model.generate = generate
                with patch("writing_cache.recall", return_value=None), patch("writing_cache.remember") as save:
                    if recover:
                        result = await model.structured("Title", {}, TITLE, on_partial=snapshots.append)
                        self.assertEqual(result, {"title": "Complete result"})
                        save.assert_called_once()
                    else:
                        with self.assertRaises(RuntimeError):
                            await model.structured("Title", {}, TITLE, on_partial=snapshots.append)
                        self.assertEqual(snapshots[-1], {})
                        save.assert_not_called()
                self.assertEqual(snapshots[:2], [{"title": "unfinished"}, {}])
                self.assertEqual(attempts, ["Title Return the requested JSON."] * 2)
                model.ready.assert_awaited_once()
                self.assertEqual(model.stop_process.await_count, 1 if recover else 2)


class FullContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_disconnect_during_prompt_sizing_restarts_at_the_current_context(self):
        model = object.__new__(LocalQwen)
        model.context_size = BASE_CONTEXT * 2
        model.fit_prompt = AsyncMock(side_effect=[httpx.ConnectError("Worker exited"), None])

        async def stop():
            model.context_size = BASE_CONTEXT

        async def ready():
            self.assertEqual(model.context_size, BASE_CONTEXT * 2)

        async def generate(messages, **kwargs):
            self.assertEqual(messages[-1]["content"], "Summarize the transcript.")
            yield '{"title":"Complete result"}'

        model.stop_process = AsyncMock(side_effect=stop)
        model.ready = AsyncMock(side_effect=ready)
        model.generate = generate
        with patch("writing_cache.recall", return_value=None), patch("writing_cache.remember") as save:
            result = await model.structured("Summarize the transcript.", "Speech", TITLE, full_context=True)
            self.assertEqual(result, {"title": "Complete result"})
            save.assert_called_once()
        self.assertEqual(model.fit_prompt.await_count, 2)
        model.stop_process.assert_awaited_once()
        model.ready.assert_awaited_once()

    async def test_generated_editorial_prompt_is_the_actual_user_message(self):
        model = object.__new__(LocalQwen)
        model.fit_prompt = AsyncMock()
        prompt = "Explain the disagreement first, then what resolved it."
        transcript = "First passage. Middle passage. Closing passage."

        async def generate(messages, **kwargs):
            self.assertEqual(messages[-1], {"role": "user", "content": prompt})
            self.assertIn(transcript, messages[1]["content"])
            self.assertIn("Editorial policy", messages[0]["content"])
            yield '{"title":"Resolution"}'

        model.generate = generate
        with patch("writing_cache.recall", return_value=None), patch("writing_cache.remember"):
            await model.structured(prompt, transcript, TITLE, policy="Editorial policy", full_context=True)
        model.fit_prompt.assert_awaited_once()

    async def test_sizes_the_templated_request_and_rejects_over_limit_without_truncation(self):
        model = object.__new__(LocalQwen)
        model.context_size = BASE_CONTEXT
        messages = [{"role": "user", "content": "all passages and the complete guide"}]
        response = Mock()
        response.json.return_value = {"prompt": "rendered with chat template"}
        model.http = AsyncMock()
        model.http.post.return_value = response
        model.tokens = AsyncMock(return_value=BASE_CONTEXT - 100)
        model.stop_process = AsyncMock()
        model.ready = AsyncMock()

        await model.fit_prompt(messages, 1000)
        self.assertEqual(model.context_size, BASE_CONTEXT * 2)
        self.assertEqual(model.http.post.call_args.kwargs["json"]["messages"], messages)
        model.tokens.assert_awaited_with("rendered with chat template")
        model.tokens.return_value = MAX_CONTEXT
        with self.assertRaisesRegex(RuntimeError, "full transcript"):
            await model.fit_prompt(messages, 1000)
        model.ready.assert_awaited_once()


class IdleStopTests(unittest.IsolatedAsyncioTestCase):
    async def test_maybe_stop_idle_stops_only_when_idle_and_unbusy(self):
        model = object.__new__(LocalQwen)
        model.lock = asyncio.Lock()
        model.process = SimpleNamespace(returncode=None)
        model.audio_users = 0
        model.last_used = 10.0
        model.stop_process = AsyncMock()

        with patch("local_qwen.time.monotonic", return_value=200.0):
            self.assertFalse(await model.maybe_stop_idle(idle_seconds=300.0))
        model.stop_process.assert_not_awaited()

        with patch("local_qwen.time.monotonic", return_value=400.0):
            self.assertFalse(await model.maybe_stop_idle(idle_seconds=300.0, busy=True))
        model.stop_process.assert_not_awaited()

        async with model.lock:
            with patch("local_qwen.time.monotonic", return_value=400.0):
                self.assertFalse(await model.maybe_stop_idle(idle_seconds=300.0))
        model.stop_process.assert_not_awaited()

        with patch("local_qwen.time.monotonic", return_value=400.0):
            self.assertTrue(await model.maybe_stop_idle(idle_seconds=300.0))
        model.stop_process.assert_awaited_once()
