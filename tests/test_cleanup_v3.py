import asyncio
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from cleanup_v3 import (
    ACT_DELETE_CORRECTION,
    ACT_DELETE_FILLER,
    ACT_DELETE_RESTART,
    ACT_KEEP,
    ACTION_NAMES,
    CASE_NAMES,
    DETECT_SKIP_REASON,
    DecodeConfig,
    PUNCT_NAMES,
    RuntimeConfig,
    SPAN_NAMES,
    SpeechCleanupManager,
    atomize,
    build_protected_terms,
    decode_action_states,
    decode_and_render_line,
    decode_span_states,
    enforce_safety,
    english_only_language,
    finish_cleaned_text,
    parse_runtime_config,
    surface_locked,
)
from cleanup_v3_onnx import _Node, fold_dynamic_matmuls
from cleanup_v3_text import (
    apply_english_casing,
    format_clock_text,
    format_itn_span,
    join_compound_vocabulary,
    normalize_developer_tokens,
    normalize_mixed_dot_emails,
)
from dictation_output import process
import httpx
from portable_dictation_history import PortableDictationHistory
from unittest.mock import patch


def _test_config(*, keep_bias: float = 0.0, delete_openers: bool = False) -> RuntimeConfig:
    punct_bias = np.zeros(9, dtype=np.float32)
    punct_bias[0] = 20.0  # Strongly prefer KEEP_RAW unless overridden
    return RuntimeConfig(
        max_seq_len=512,
        action_start=np.zeros(15, dtype=np.float64),
        action_end=np.zeros(15, dtype=np.float64),
        action_trans=np.zeros((15, 15), dtype=np.float64),
        punct_weight=np.zeros((9, 131), dtype=np.float32),
        punct_bias=punct_bias,
        prefix_tokens=True,
        decode=DecodeConfig(keep_bias=keep_bias, delete_openers=delete_openers),
        decode_by_asr={},
    )


class CleanupV3UnitTests(unittest.IsolatedAsyncioTestCase):
    def test_atomize_lossless_roundtrip(self):
        cases = [
            ("So—um—the", ["So", "um", "the"]),
            ("嗯，useState很好。", ["嗯", "，", "useState", "很", "好", "。"]),
            ("a--um–b", ["a", "um", "b"]),
            ("--no-verify follow-up", ["--no-verify", "follow-up"]),
            ("https://x.test/a--b?q=中 a@b.test", ["https://x.test/a--b?q=中", "a@b.test"]),
            ("  “hello,”\tworld!  ", ["“hello,”", "world!"]),
        ]
        for text, expected in cases:
            atoms = atomize(text)
            self.assertEqual([a.core for a in atoms.items], expected)
            rebuilt = atoms.leading + "".join(a.core + a.trailing_sep for a in atoms.items)
            self.assertEqual(rebuilt, text)

    def test_runtime_config_validation(self):
        raw = {
            "schema_version": 3,
            "max_seq_len": 512,
            "expected_folded_matmuls": 50,
            "prefix_tokens": True,
            "action_crf": {
                "start": [0.0] * 15,
                "end": [0.0] * 15,
                "trans": [[0.0] * 15 for _ in range(15)],
            },
            "punct_pair": {
                "weight": [[0.0] * 131 for _ in range(9)],
                "bias": [0.0] * 9,
            },
            "schema": {
                "heads": {
                    "action": list(ACTION_NAMES),
                    "punct_edit": list(PUNCT_NAMES),
                    "case_edit": list(CASE_NAMES),
                    "span": list(SPAN_NAMES),
                }
            },
        }
        cfg = parse_runtime_config(json.dumps(raw))
        self.assertEqual(cfg.max_seq_len, 512)
        self.assertTrue(cfg.prefix_tokens)

        bad = dict(raw, schema_version=2)
        with self.assertRaises(ValueError):
            parse_runtime_config(json.dumps(bad))

    def test_crf_structural_masks_and_joint_span_gating(self):
        cfg = _test_config(keep_bias=0.0)
        # B_FILLER(4) -> I_FILLER(5) must finish with E_FILLER(6), never KEEP(0)
        emissions = np.zeros((3, 15), dtype=np.float32)
        emissions[0, 4] = 20.0
        emissions[1, 5] = 20.0
        emissions[2, 0] = 10.0
        states = decode_action_states(cfg, emissions, DecodeConfig(keep_bias=0.0, min_span_prob=0.5))
        self.assertEqual(states, [4, 5, 6])

        # Low-confidence 2-token span gated back to KEEP by joint posterior
        weak = np.full((3, 15), -20.0, dtype=np.float32)
        weak[0, 0] = 0.0
        weak[0, 4] = 0.2
        weak[1, 0] = 0.0
        weak[1, 6] = 0.2
        weak[2, 0] = 10.0
        self.assertEqual(
            decode_action_states(cfg, weak, DecodeConfig(keep_bias=0.0, min_span_prob=0.7)),
            [0, 0, 0],
        )

        # BIO span CRF blocks orphan I_CODE(8)
        span_em = np.zeros((1, 11), dtype=np.float32)
        span_em[0, 8] = 12.0
        self.assertEqual(decode_span_states(span_em, 0.5), [0])

    def test_permanent_safety_kernel(self):
        # Protected vocabulary, digits, and negations cannot be dropped by fillers
        words = ["Tell", "Priya", "the", "kubectl", "rollout", "did", "not", "finish", "by", "5pm."]
        actions = [ACT_KEEP, ACT_DELETE_FILLER, ACT_KEEP, ACT_DELETE_FILLER, ACT_KEEP, ACT_KEEP, ACT_DELETE_FILLER, ACT_KEEP, ACT_KEEP, ACT_DELETE_FILLER]
        enforce_safety(words, actions, [False] * len(words), build_protected_terms(("Priya", "kubectl")))
        self.assertEqual(actions, [ACT_KEEP] * len(words))

        # Paired reparandum+cue CAN replace digits ("15, sorry, 50")
        corr_words = ["15,", "sorry,", "50"]
        corr_actions = [ACT_DELETE_CORRECTION, ACT_DELETE_CORRECTION, ACT_KEEP]
        enforce_safety(corr_words, corr_actions, [True, True, False], frozenset())
        self.assertEqual(corr_actions, [ACT_DELETE_CORRECTION, ACT_DELETE_CORRECTION, ACT_KEEP])

        # Right-context quotative "like" is kept, filler "like" is removed
        q_words = ["she", "was", "like", "we", "should", "wait"]
        q_actions = [ACT_KEEP, ACT_KEEP, ACT_DELETE_FILLER, ACT_KEEP, ACT_KEEP, ACT_KEEP]
        enforce_safety(q_words, q_actions, [False] * 6, frozenset())
        self.assertEqual(q_actions[2], ACT_KEEP)

        f_words = ["it", "was", "like", "super", "flaky"]
        f_actions = [ACT_KEEP, ACT_KEEP, ACT_DELETE_FILLER, ACT_KEEP, ACT_KEEP]
        enforce_safety(f_words, f_actions, [False] * 5, frozenset())
        self.assertEqual(f_actions[2], ACT_DELETE_FILLER)

        # Subordinate "I mean" after "when" is restored while discourse "I mean" stays deleted (Hex #3564)
        sub_words = "When I mean best flight, I mean if we can".split()
        sub_actions = [ACT_KEEP] * len(sub_words)
        sub_actions[1] = sub_actions[2] = sub_actions[5] = sub_actions[6] = ACT_DELETE_FILLER
        enforce_safety(sub_words, sub_actions, [False] * len(sub_words), frozenset())
        self.assertEqual(sub_actions[1:3], [ACT_KEEP, ACT_KEEP])
        self.assertEqual(sub_actions[5:7], [ACT_DELETE_FILLER, ACT_DELETE_FILLER])

        # Bridged exact repeat exempts repeated prefix ("can't we uh can't we ship")
        rep_words = ["can't", "we", "uh", "can't", "we", "ship"]
        rep_actions = [ACT_DELETE_RESTART, ACT_DELETE_RESTART, ACT_DELETE_FILLER, ACT_KEEP, ACT_KEEP, ACT_KEEP]
        enforce_safety(rep_words, rep_actions, [False] * 6, frozenset())
        self.assertEqual(rep_actions[:3], [ACT_DELETE_RESTART, ACT_DELETE_RESTART, ACT_DELETE_FILLER])

    def test_decode_and_render_with_recapitalization_and_post_passes(self):
        cfg = _test_config()
        line = "Um, so we ship"
        atoms = atomize(line)
        n = len(atoms.items)
        action = np.zeros((n, 15), dtype=np.float32)
        for i, a in enumerate(atoms.items):
            action[i, 3 if a.core.rstrip(",").lower() in ("um", "so") else 0] = 20.0
        left = np.zeros((n, 64), dtype=np.float32)
        right = np.zeros((n, 64), dtype=np.float32)
        case = np.zeros((n, 4), dtype=np.float32)
        case[:, 0] = 20.0
        span = np.zeros((n, 11), dtype=np.float32)
        span[:, 0] = 20.0
        rendered = decode_and_render_line(line, action, left, right, case, span, cfg)
        self.assertEqual(rendered, "We ship")

    def test_itn_clock_email_dev_and_casing_passes(self):
        self.assertEqual(format_itn_span("NUMBER", ["two", "hundred", "fifty"]), "250")
        self.assertEqual(format_itn_span("NUMBER", ["forty", "two", "dollars", "and", "fifty", "cents"]), "$42.50")
        self.assertEqual(format_itn_span("UNIT", ["fifty", "milliseconds"]), "50 milliseconds")
        self.assertEqual(format_itn_span("UNIT", ["seventy", "two", "degrees", "fahrenheit"]), "72 °F")
        self.assertIsNone(format_itn_span("UNIT", ["twenty", "second"]))
        self.assertEqual(format_itn_span("EMAIL", ["priya", "at", "example", "dot", "com"]), "priya@example.com")
        self.assertEqual(format_itn_span("CODE", ["foo", "underscore", "bar"]), "foo_bar")
        self.assertEqual(format_itn_span("CODE", ["use", "state"]), "useState")
        self.assertIsNone(format_itn_span("CODE", ["extra", "slash", "icon"]))

        # Clock formatting: dotted, 24h military (same-sentence time context), and explicitly time-anchored ranges.
        self.assertEqual(format_clock_text("Meet at 2.30."), "Meet at 2:30.")
        self.assertEqual(format_clock_text("Let's meet at 1830."), "Let's meet at 18:30.")
        self.assertEqual(format_clock_text("Call me at 10.15 tomorrow."), "Call me at 10:15 tomorrow.")
        self.assertEqual(format_clock_text("1830 local time"), "18:30 local time")
        self.assertEqual(format_clock_text("at 1830 local."), "at 18:30 local.")
        self.assertEqual(format_clock_text("9 to 17, 30 local"), "9:00 to 17:30 local")
        self.assertEqual(format_clock_text("between 0 through 23, 05 utc"), "between 0:00 through 23:05 utc")
        # Numeric counts, IDs, measurements, settings, prices, years, and cross-clause cues stay untouched.
        for kept in (
            "Please add 1830 local businesses to the report.",
            "Update the unit from 0018 to 0020.",
            "The pH is stable at 7.30 today.",
            "We stand at 1830 votes.",
            "The zoom is set at 2.30.",
            "Let's meet tomorrow. The zoom is set at 2.30.",
            "Let's meet tomorrow, and the pH is at 7.30.",
            "Increase the count from 18 to 20, 30 minutes before lunch",
            "Increase the count from 18 to 20, 30",
            "Stock trading at 2.30 and 2.30 GB.",
            "in 2026",
            "by 2030",
            "port 1800",
        ):
            self.assertEqual(format_clock_text(kept), kept)

        # Inline backtick code spans are never stripped or rewritten by ITN/post-passes.
        self.assertIsNone(format_itn_span("EMAIL", ["`alex", "at", "example", "dot", "com`"]))
        for code_line in (
            "Keep `alex at example dot com` intact.",
            "Keep `Alex.smith at example.com` and `at 2.30` intact.",
            "Check `main dot rs` and `Cloud sync` inside code.",
        ):
            self.assertEqual(finish_cleaned_text(code_line, ("CloudSync",)), code_line)
            self.assertEqual(join_compound_vocabulary(code_line, ("CloudSync",)), code_line)
            self.assertEqual(format_clock_text(code_line), code_line)

        self.assertEqual(
            join_compound_vocabulary("Switch Cloud sync to stream kit.", ("CloudSync", "stream-kit")),
            "Switch CloudSync to stream-kit.",
        )
        # Spoken mixed-dot emails normalize, while literal emails & URLs are NEVER rewritten.
        self.assertEqual(
            normalize_mixed_dot_emails("Email Alex.smith at example.com."),
            "Email alex.smith@example.com.",
        )
        for literal in (
            "Hi Elena Morales, I sent the summary to elena.morals@example.com today.",
            "Hi Elena Morales, check https://example.com/u/elena.morals@example.com today.",
        ):
            self.assertEqual(finish_cleaned_text(literal), literal)

        self.assertEqual(normalize_developer_tokens("Update main dot rs to v two dot one."), "Update main.rs to v2.1.")
        self.assertEqual(normalize_developer_tokens("Ship v2 dot 1 and types dot d dot ts."), "Ship v2.1 and types.d.ts.")
        self.assertEqual(normalize_developer_tokens("v two dot com"), "v two dot com")
        self.assertEqual(
            apply_english_casing("keep the layout. Until we confirm i'm ready. and then ship."),
            "keep the layout until we confirm I'm ready. And then ship.",
        )
        self.assertEqual(finish_cleaned_text("Check main dot rs. i think it works."), "Check main.rs. I think it works.")
        # surface_locked parity with Hex safety.rs (em-dash is not locked; Unicode superscripts are locked)
        self.assertFalse(surface_locked("hello—world"))
        self.assertFalse(surface_locked("42"))
        self.assertTrue(surface_locked("x²"))
        self.assertTrue(surface_locked("useState"))

    def test_onnx_weight_only_int8_folding_and_pruning(self):
        inits = {
            "w_q": np.array([[2, -4], [6, 8]], dtype=np.int8),
            "w_zp": np.array([0, 2], dtype=np.int8),
            "w_s": np.array([0.5, 0.25], dtype=np.float32),
        }
        nodes = [
            _Node("DynamicQuantizeLinear", ["x"], ["x_q", "x_s", "x_zp"], "dql", {}),
            _Node("Mul", ["x_s", "w_s"], ["s_mul"], "scales", {}),
            _Node("MatMulInteger", ["x_q", "w_q", "x_zp", "w_zp"], ["y_q"], "mmi", {}),
            _Node("Cast", ["y_q"], ["y_f32"], "cast", {"to": 1}),
            _Node("Mul", ["y_f32", "s_mul"], ["out"], "out_mul", {}),
        ]
        pruned_nodes, pruned_inits, folded = fold_dynamic_matmuls(nodes, inits, ["out"])
        self.assertEqual(folded, 1)
        self.assertEqual(len(pruned_nodes), 1)
        self.assertEqual(pruned_nodes[0].op, "MatMul")
        self.assertEqual(pruned_nodes[0].inputs, ["x", "w_q__dequant_f32"])
        self.assertEqual(list(pruned_inits.keys()), ["w_q__dequant_f32"])
        np.testing.assert_allclose(pruned_inits["w_q__dequant_f32"], [[1.0, -1.5], [3.0, 1.5]])
        # Second pass on FP32 graph is a no-op
        _, _, folded2 = fold_dynamic_matmuls(pruned_nodes, pruned_inits, ["out"])
        self.assertEqual(folded2, 0)

    async def test_profile_order_places_cleanup_before_script_and_rewrite(self):
        events: list[tuple[str, str]] = []

        async def fake_cleanup(value):
            events.append(("cleanup", value))
            return {"text": value.replace("um ", ""), "applied": True, "fallback": None}

        async def fake_script(_script, value, *_args, **_kwargs):
            events.append(("script", value))
            return f"[{value}]"

        async def fake_rewrite(value):
            events.append(("rewrite", value))
            return value.upper()

        with patch("dictation_output.run_script", side_effect=fake_script):
            # script -> rewrite MUST run cleanup -> script -> rewrite
            res = await process(
                "hello um world",
                ("script", "rewrite"),
                script="export default s => s",
                script_digest="d",
                script_allowed=lambda: True,
                rewrite=fake_rewrite,
                speech_cleanup=fake_cleanup,
            )
            self.assertEqual(res.text, "[HELLO WORLD]")
            self.assertEqual(events, [
                ("cleanup", "hello um world"),
                ("script", "hello world"),
                ("rewrite", "[hello world]"),
            ])

            # Configured corrections run BEFORE cleanup, then script -> rewrite
            events.clear()
            res2 = await process(
                "foo um bar",
                ("replace", "script", "rewrite"),
                replacements="foo => baz",
                script="export default s => s",
                script_digest="d",
                script_allowed=lambda: True,
                rewrite=fake_rewrite,
                speech_cleanup=fake_cleanup,
            )
            self.assertEqual(res2.text, "[BAZ BAR]")
            self.assertEqual(events, [
                ("cleanup", "baz um bar"),
                ("script", "baz bar"),
                ("rewrite", "[baz bar]"),
            ])

            # Named local:<id> transforms run AFTER cleanup (just like script/rewrite).
            events.clear()
            res3 = await process(
                "foo um bar",
                ("replace", "local:add-label", "rewrite"),
                replacements="foo => baz",
                script="export default s => s",
                script_digest="d",
                script_allowed=lambda: True,
                rewrite=fake_rewrite,
                speech_cleanup=fake_cleanup,
            )
            self.assertEqual(res3.text, "[BAZ BAR]")
            self.assertEqual(events, [
                ("cleanup", "baz um bar"),
                ("script", "baz bar"),
                ("rewrite", "[baz bar]"),
            ])

        # Managed DisableTransforms skips speech cleanup just like other transforms.
        from output_transform_policy import TransformPolicy
        events.clear()
        with patch("dictation_output.current_policy", return_value=TransformPolicy.DISABLED):
            res_disabled = await process(
                "hello um world",
                ("replace",),
                replacements="world => team",
                speech_cleanup=fake_cleanup,
            )
        self.assertEqual(res_disabled.text, "hello um team")
        self.assertEqual(events, [])

    async def test_httpx_errors_fail_open_in_output_pipeline(self):
        for err in (
            httpx.ReadTimeout("timed out"),
            httpx.HTTPStatusError(
                "422",
                request=httpx.Request("POST", "http://127.0.0.1/api/native/speech-cleanup/clean"),
                response=httpx.Response(422),
            ),
        ):
            async def boom(_value, e=err):
                raise e

            res = await process("keep verbatim", (), speech_cleanup=boom)
            self.assertEqual(res.text, "keep verbatim")
            self.assertEqual(res.processing.fallbacks, ("cleanup",))

    async def test_timed_out_coreml_worker_is_detached_before_next_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SpeechCleanupManager(Path(tmp))
            killed: list[int] = []

            class FakeProc:
                def __init__(self, pid):
                    self.pid = pid
                    self.returncode = None
                    self.stdin = None
                    self.stdout = None

                def kill(self):
                    self.returncode = -9
                    killed.append(self.pid)

                async def wait(self):
                    return self.returncode

            cfg = _test_config()
            first_proc = FakeProc(1)
            second_proc = FakeProc(2)

            class FakeTok:
                def windows(self, words, _asr, _casual, **_kw):
                    return [(0, list(range(len(words))), list(range(len(words))))]

            # Seed warm Core ML worker #1
            mgr._worker = first_proc
            mgr._active_backend = "coreml"
            mgr._config = cfg
            mgr._tokenizer = FakeTok()

            seen_procs: list[int] = []

            async def fake_predict(proc, input_ids):
                seen_procs.append(proc.pid)
                if proc.pid == 1:
                    await asyncio.sleep(0.5)  # Exceeds budget
                n = len(input_ids)
                action = np.zeros((n, 15), dtype=np.float32)
                action[:, 0] = 20.0
                if proc.pid == 2:
                    action[0, 3] = 30.0  # Delete first word ("Um,")
                return (
                    action,
                    np.zeros((n, 64), dtype=np.float32),
                    np.zeros((n, 64), dtype=np.float32),
                    np.tile(np.array([20.0, 0.0, 0.0, 0.0], dtype=np.float32), (n, 1)),
                    np.tile(np.array([20.0] + [0.0] * 10, dtype=np.float32), (n, 1)),
                )

            async def fake_start():
                mgr._worker = second_proc
                mgr._active_backend = "coreml"
                mgr._config = cfg
                mgr._tokenizer = FakeTok()

            with (
                patch.object(mgr, "status", return_value="ready"),
                patch.object(mgr, "_budget_seconds", return_value=0.05),
                patch.object(mgr, "_start_worker", side_effect=fake_start),
                patch("cleanup_v3._predict_coreml_proc", side_effect=fake_predict),
            ):
                # Start first request (slow, will time out) and immediately queue a second request.
                t1 = asyncio.create_task(mgr.clean("first slow text", languages=("en",)))
                await asyncio.sleep(0.01)
                t2 = asyncio.create_task(mgr.clean("Um, fresh text", languages=("en",)))
                r1, r2 = await asyncio.gather(t1, t2)

            self.assertFalse(r1.applied)
            self.assertEqual(r1.text, "first slow text")
            self.assertIn(1, killed)
            # Second request MUST NEVER read proc 1's pipe; it must fail open or run on fresh proc 2.
            self.assertNotIn("first", r2.text)
            if r2.applied:
                self.assertEqual(r2.text, "Fresh text")
                self.assertEqual(seen_procs, [1, 2])
            await mgr.close()

    async def test_first_install_download_triggers_warmup_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SpeechCleanupManager(Path(tmp))
            warm_statuses: list[str] = []

            def fake_download(_lib, **_kw):
                return Path(tmp) / "models" / "cleanup-v3"

            orig_warm = mgr.warm

            def spy_warm():
                warm_statuses.append(mgr.status())
                return orig_warm()

            with (
                patch("cleanup_v3.download_model", side_effect=fake_download),
                patch("cleanup_v3.detect_installed_backend", return_value="onnx"),
                patch.object(mgr, "warm", side_effect=spy_warm),
                patch.object(mgr, "_warm_worker", return_value=None),
            ):
                mgr._downloading = asyncio.create_task(mgr._run_download())
                await mgr._downloading

            # Status MUST be "ready" (not "downloading") when _run_download calls warm().
            self.assertEqual(warm_statuses, ["ready"])
            await mgr.close()

    async def test_language_gating_and_dictation_output_integration(self):
        self.assertTrue(english_only_language(("en",)))
        self.assertTrue(english_only_language(("en-US",)))
        self.assertFalse(english_only_language(()))
        self.assertFalse(english_only_language(("es",)))

        with tempfile.TemporaryDirectory() as tmp:
            manager = SpeechCleanupManager(Path(tmp))
            # Detect automatically skips cleanly with explicit reason
            detect_res = await manager.clean("Um hello", languages=())
            self.assertEqual(detect_res.text, "Um hello")
            self.assertFalse(detect_res.applied)
            self.assertEqual(detect_res.fallback, DETECT_SKIP_REASON)

            # Non-English skips silently
            es_res = await manager.clean("Hola mundo", languages=("es",))
            self.assertEqual(es_res.text, "Hola mundo")
            self.assertIsNone(es_res.fallback)

            # Numbers-only skips silently
            num_res = await manager.clean("1234", languages=("en",), is_numbers_only=True)
            self.assertEqual(num_res.text, "1234")
            self.assertIsNone(num_res.fallback)

        # Output pipeline runs speech_cleanup before rewrite and preserves text on failure
        calls = []

        async def fake_cleanup(value):
            calls.append(("cleanup", value))
            return {"text": value.replace("um ", ""), "applied": True, "fallback": None}

        async def fake_rewrite(value):
            calls.append(("rewrite", value))
            return value.upper()

        result = await process("hello um world", ("rewrite",), rewrite=fake_rewrite, speech_cleanup=fake_cleanup)
        self.assertEqual(result.text, "HELLO WORLD")
        self.assertEqual(calls, [("cleanup", "hello um world"), ("rewrite", "hello world")])
        self.assertTrue(result.processing.cleanup_attempted)
        self.assertTrue(result.processing.rewrite_attempted)
        self.assertEqual(result.processing.fallbacks, ())

        async def failing_cleanup(_value):
            raise RuntimeError("timed out")

        failed = await process("keep this exact", (), speech_cleanup=failing_cleanup)
        self.assertEqual(failed.text, "keep this exact")
        self.assertEqual(failed.processing.fallbacks, ("cleanup",))

    def test_inline_code_span_protected_in_render_v3(self):
        cfg = _test_config()
        line = "Use `alex at example dot com` here"
        atoms = atomize(line)
        n = len(atoms.items)
        action = np.zeros((n, 15), dtype=np.float32)
        action[:, 0] = 20.0
        left = np.zeros((n, 64), dtype=np.float32)
        right = np.zeros((n, 64), dtype=np.float32)
        case = np.zeros((n, 4), dtype=np.float32)
        case[:, 0] = 20.0
        # Even if the neural span head tags the inline code as B_EMAIL/I_EMAIL, it must stay literal.
        span = np.zeros((n, 11), dtype=np.float32)
        span[:, 0] = 20.0
        span[1, 3] = 30.0  # B_EMAIL on `alex
        span[2, 4] = 30.0  # I_EMAIL on at
        span[3, 4] = 30.0  # I_EMAIL on example
        span[4, 4] = 30.0  # I_EMAIL on dot
        span[5, 4] = 30.0  # I_EMAIL on com`
        rendered = decode_and_render_line(line, action, left, right, case, span, cfg)
        self.assertEqual(rendered, line)

    def test_malformed_runtime_config_does_not_crash_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_dir = Path(tmp) / "models" / "cleanup-v3"
            model_dir.mkdir(parents=True)
            (model_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
            # Malformed types (null max_seq_len, list schema) that previously caused TypeError/AttributeError
            for bad_json in (
                '{"schema_version": 3, "max_seq_len": null}',
                '{"schema_version": 3, "max_seq_len": 128, "schema": []}',
                '{"schema_version": 3, "max_seq_len": 128, "action_crf": null}',
                '{"schema_version": 3, "max_seq_len": 128, "decode": []}',
            ):
                (model_dir / "runtime.json").write_text(bad_json, encoding="utf-8")
                with self.assertRaises(ValueError):
                    parse_runtime_config(bad_json)
                mgr = SpeechCleanupManager(Path(tmp))
                self.assertIn(mgr.status(), ("notInstalled", "unavailable"))

    async def test_disable_during_download_does_not_start_worker(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SpeechCleanupManager(Path(tmp))
            release_gate = threading.Event()
            started = threading.Event()
            installed = False

            def slow_download(_lib, **_kw):
                nonlocal installed
                started.set()
                release_gate.wait(timeout=2.0)
                installed = True
                return Path(tmp) / "models" / "cleanup-v3"

            warm_calls: list[bool] = []
            with (
                patch("cleanup_v3.download_model", side_effect=slow_download),
                patch("cleanup_v3.detect_installed_backend", side_effect=lambda *_a, **_kw: "onnx" if installed else None),
                patch.object(mgr, "warm", side_effect=lambda: warm_calls.append(True) or True),
            ):
                self.assertEqual(mgr.prepare(), "downloading")
                for _ in range(200):
                    if started.is_set():
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(started.is_set())
                await mgr.release()
                release_gate.set()
                if mgr._downloading is not None:
                    await mgr._downloading

            self.assertEqual(warm_calls, [])
            await mgr.close()

    async def test_timed_out_onnx_keeps_slot_occupied_until_background_exits(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SpeechCleanupManager(Path(tmp))
            cfg = _test_config()
            in_call = threading.Event()
            allow_exit = threading.Event()
            concurrent_peak = 0
            active = 0
            lock = threading.Lock()

            class SlowOnnx:
                def run_heads(self, input_ids):
                    nonlocal active, concurrent_peak
                    with lock:
                        active += 1
                        concurrent_peak = max(concurrent_peak, active)
                    try:
                        in_call.set()
                        allow_exit.wait(timeout=2.0)
                        n = len(input_ids)
                        action = np.zeros((n, 15), dtype=np.float32)
                        action[:, 0] = 20.0
                        return (
                            action,
                            np.zeros((n, 64), dtype=np.float32),
                            np.zeros((n, 64), dtype=np.float32),
                            np.tile(np.array([20.0, 0.0, 0.0, 0.0], dtype=np.float32), (n, 1)),
                            np.tile(np.array([20.0] + [0.0] * 10, dtype=np.float32), (n, 1)),
                        )
                    finally:
                        with lock:
                            active -= 1

            class FakeTok:
                def windows(self, words, _asr, _casual, **_kw):
                    return [(0, list(range(len(words))), list(range(len(words))))]

            mgr._onnx_model = SlowOnnx()
            mgr._active_backend = "onnx"
            mgr._config = cfg
            mgr._tokenizer = FakeTok()

            with (
                patch.object(mgr, "status", return_value="ready"),
                patch.object(mgr, "_budget_seconds", return_value=0.04),
            ):
                r1 = await mgr.clean("first request", languages=("en",))
                self.assertFalse(r1.applied)
                self.assertTrue(in_call.is_set())
                # Second request arrives while first background ONNX call is still running:
                # it MUST NOT start a second overlapping ONNX thread.
                r2 = await mgr.clean("second request", languages=("en",))
                self.assertFalse(r2.applied)
                self.assertEqual(concurrent_peak, 1)
                # Release background call; subsequent request succeeds cleanly.
                allow_exit.set()
                if mgr._onnx_inflight is not None:
                    await mgr._onnx_inflight
                r3 = await mgr.clean("third request", languages=("en",))
                self.assertTrue(r3.applied)
                self.assertEqual(concurrent_peak, 1)
            await mgr.close()

    async def test_in_flight_clean_after_release_does_not_restart_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SpeechCleanupManager(Path(tmp))
            starts = 0

            async def spy_start():
                nonlocal starts
                starts += 1

            with (
                patch.object(mgr, "status", return_value="ready"),
                patch.object(mgr, "_start_worker", side_effect=spy_start),
            ):
                # User toggles cleanup OFF while a dictation is still waiting on ASR.
                await mgr.release()
                # A delayed automatic capture warm-up MUST honor Off and NOT re-enable cleanup.
                self.assertFalse(mgr.warm())
                res = await mgr.clean("Um, already in flight.", languages=("en",))
                self.assertFalse(res.applied)
                self.assertIsNone(res.fallback)
                self.assertEqual(res.text, "Um, already in flight.")
                self.assertEqual(starts, 0)
            await mgr.close()

    async def test_onnx_warmup_after_off_on_shares_foreground_inference_slot(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SpeechCleanupManager(Path(tmp))
            cfg = _test_config()
            fg_entered = threading.Event()
            fg_allow_exit = threading.Event()
            concurrent_peak = 0
            active = 0
            lock = threading.Lock()

            def _dummy_heads(n: int):
                action = np.zeros((n, 15), dtype=np.float32)
                action[:, 0] = 20.0
                return (
                    action,
                    np.zeros((n, 64), dtype=np.float32),
                    np.zeros((n, 64), dtype=np.float32),
                    np.tile(np.array([20.0, 0.0, 0.0, 0.0], dtype=np.float32), (n, 1)),
                    np.tile(np.array([20.0] + [0.0] * 10, dtype=np.float32), (n, 1)),
                )

            class TrackingOnnx:
                def __init__(self, slow: bool):
                    self.slow = slow

                def run_heads(self, input_ids):
                    nonlocal active, concurrent_peak
                    with lock:
                        active += 1
                        concurrent_peak = max(concurrent_peak, active)
                    try:
                        if self.slow:
                            fg_entered.set()
                            fg_allow_exit.wait(timeout=2.0)
                        return _dummy_heads(len(input_ids))
                    finally:
                        with lock:
                            active -= 1

            class FakeTok:
                def windows(self, words, _asr, _casual, **_kw):
                    return [(0, list(range(len(words))), list(range(len(words))))]

            folder = Path(tmp) / "models" / "cleanup-v3"
            folder.mkdir(parents=True)
            (folder / "tokenizer.json").write_text("{}", encoding="utf-8")
            (folder / "cleanup_tagger_v3.int8.onnx").write_bytes(b"stub")
            (folder / "runtime.json").write_text("{}", encoding="utf-8")

            mgr._onnx_model = TrackingOnnx(slow=True)
            mgr._active_backend = "onnx"
            mgr._config = cfg
            mgr._tokenizer = FakeTok()

            with (
                patch.object(mgr, "status", return_value="ready"),
                patch.object(mgr, "_budget_seconds", return_value=0.04),
                patch("cleanup_v3.detect_installed_backend", return_value="onnx"),
                patch("cleanup_v3.parse_runtime_config", return_value=cfg),
                patch("cleanup_v3.WindowTokenizer", return_value=FakeTok()),
                patch("cleanup_v3_onnx.OnnxCleanupModel", side_effect=lambda *_a, **_kw: TrackingOnnx(slow=False)),
            ):
                # 1. Timed-out foreground ONNX inference still occupies the slot.
                r1 = await mgr.clean("slow request", languages=("en",))
                self.assertFalse(r1.applied)
                self.assertTrue(fg_entered.is_set())
                # 2. User toggles Off then explicitly On (prepare) while background inference is still running.
                await mgr.release()
                self.assertEqual(mgr.prepare(), "ready")
                await asyncio.sleep(0.05)
                # Warm-up MUST be waiting on the foreground slot, not overlapping it!
                self.assertEqual(concurrent_peak, 1)
                self.assertFalse(mgr._is_loaded())
                # 3. Once the timed-out inference exits, warm-up proceeds and succeeds without overlap.
                fg_allow_exit.set()
                if mgr._warming is not None:
                    await mgr._warming
                self.assertTrue(mgr._is_loaded())
                self.assertEqual(concurrent_peak, 1)
            await mgr.close()

    async def test_multiline_code_fence_skipped_before_inference(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SpeechCleanupManager(Path(tmp))
            cfg = _test_config()
            scored_lines: list[list[str]] = []

            class FakeTok:
                def windows(self, words, _asr, _casual, **_kw):
                    return [(0, list(range(len(words))), list(range(len(words))))]

            async def spy_score(words, _asr, _casual, **_kw):
                scored_lines.append(list(words))
                n = len(words)
                action = np.zeros((n, 15), dtype=np.float32)
                action[:, 0] = 20.0
                if words and words[0].lower().rstrip(",") == "um":
                    action[0, 3] = 30.0
                return (
                    action,
                    np.zeros((n, 64), dtype=np.float32),
                    np.zeros((n, 64), dtype=np.float32),
                    np.tile(np.array([20.0, 0.0, 0.0, 0.0], dtype=np.float32), (n, 1)),
                    np.tile(np.array([20.0] + [0.0] * 10, dtype=np.float32), (n, 1)),
                )

            mgr._onnx_model = object()
            mgr._active_backend = "onnx"
            mgr._config = cfg
            mgr._tokenizer = FakeTok()

            text = (
                "Um, look at this:\n"
                "```python\n"
                "sep = \"```\"\n"
                "alex at example dot com\n"
                "Send on Tuesday, no wait, Wednesday.\n"
                "```\n"
                "Um, thanks."
            )
            with (
                patch.object(mgr, "status", return_value="ready"),
                patch.object(mgr, "_score_line", side_effect=spy_score),
            ):
                res = await mgr.clean(text, languages=("en",))

            self.assertTrue(res.applied)
            self.assertEqual(
                res.text,
                (
                    "Look at this:\n"
                    "```python\n"
                    "sep = \"```\"\n"
                    "alex at example dot com\n"
                    "Send on Tuesday, no wait, Wednesday.\n"
                    "```\n"
                    "Thanks."
                ),
            )
            # Interior fenced lines (including after embedded triple-backticks) were NEVER sent to the model.
            self.assertEqual(len(scored_lines), 2)
            await mgr.close()

    def test_portable_history_persists_speech_cleanup_and_raw_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = PortableDictationHistory(Path(tmp))
            history.initialize()
            self.assertFalse(history.voice_input()["speechCleanup"])
            history.configure(speech_cleanup=True)
            self.assertTrue(history.voice_input()["speechCleanup"])
            self.assertTrue(history.cli_settings()["dictation.speechCleanup"])
            history.apply_cli_settings({"dictation.speechCleanup": False})
            self.assertFalse(history.voice_input()["speechCleanup"])

            saved, _ = history.record({
                "id": "entry-raw-1",
                "time": 1_800_000_000.0,
                "text": "We can ship today.",
                "raw": "We can, uh, ship today.",
                "app": "Notes",
                "seconds": 2.0,
                "inferenceMs": 45,
                "totalMs": 60,
            })
            self.assertTrue(saved)
            page = history.page(include_timing=True, legacy=True)
            self.assertEqual(page["entries"][0]["text"], "We can ship today.")
            self.assertEqual(page["entries"][0]["raw"], "We can, uh, ship today.")
            cli_page = history.page(raw=True)
            self.assertEqual(cli_page["entries"][0]["final_text"], "We can ship today.")
            self.assertEqual(cli_page["entries"][0]["raw_text"], "We can, uh, ship today.")


if __name__ == "__main__":
    unittest.main()
