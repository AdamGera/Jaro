"""On-device CleanupTaggerV3.1 dictation cleanup (Hex schema-3 contract, Core ML CPU-only on macOS).

Removes English disfluencies (fillers, restarts, spoken self-corrections), adjusts
punctuation/casing conservatively, and formats spoken numbers, emails, links, and
developer tokens—while preserving custom vocabulary, digits, code, and negations
and failing open to the raw transcript on any error or missed deadline.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import time
from unicodedata import normalize
import zipfile

import numpy as np

from cleanup_v3_text import (
    apply_english_casing,
    fenced_line_mask,
    format_clock_text,
    format_itn_span,
    is_cjk_char,
    join_compound_vocabulary,
    norm_word,
    normalize_developer_tokens,
    normalize_mixed_dot_emails,
)
from engine_paths import WORKSPACE_ROOT

logger = logging.getLogger(__name__)

# Pinned CleanupTaggerV3.1 artifacts (Apache-2.0, ModernBERT-base INT8).
ARTIFACT_TAG = "model-cleanup-tagger-3"
ARTIFACT_MACOS_ASSET = "HexCleanupTagger-3-macos.zip"
ARTIFACT_MACOS_BYTES = 30_444_561
ARTIFACT_MACOS_SHA256 = "7fe0c6d2d0330ad0ed7ceaf82c518cef4c04b12b28dfd12490a7dca9cdc1f603"
ARTIFACT_ONNX_ASSET = "HexCleanupTagger-3-onnx.zip"
ARTIFACT_ONNX_BYTES = 26_975_342
ARTIFACT_ONNX_SHA256 = "e8e468e3e36b45a0c62f6aab136a49ecb0de451e43690f02bffe5303140c42ce"
# Backwards-compatible aliases (macOS default constants).
ARTIFACT_ASSET = ARTIFACT_MACOS_ASSET
ARTIFACT_URL = f"https://github.com/anomalyco/hex/releases/download/{ARTIFACT_TAG}/{ARTIFACT_ASSET}"
ARTIFACT_BYTES = ARTIFACT_MACOS_BYTES
ARTIFACT_SHA256 = ARTIFACT_MACOS_SHA256
ARTIFACT_ROOT = "cleanup-v3"
MAX_ZIP_ENTRIES = 64
MAX_ZIP_UNPACKED_BYTES = 64 << 20

# Worker framing & lifecycle budgets (matching Hex docs/cleanup-v3-runtime.md & budget.rs).
_U32 = struct.Struct("<I")
_WARM_BUDGET_S = 0.35
_PER_WINDOW_BUDGET_S = 0.25
_LOADING_BUDGET_S = 1.00
_WORDS_PER_WINDOW = 300
_WORKER_STARTUP_S = 60.0
_WORKER_IDLE_S = 300.0
_RETRY_COOLDOWN_S = 60.0
_LOAD_RETRY_COOLDOWN_S = 2.0
_WARM_UP_TEXT = "Um, so I was going to send the notes at two thirty, actually let's meet tomorrow."

ACTION_NAMES = (
    "KEEP", "B_OPENER", "I_OPENER", "S_FILLER",
    "B_FILLER", "I_FILLER", "E_FILLER",
    "S_RESTART", "B_RESTART", "I_RESTART", "E_RESTART",
    "B_REPARANDUM", "I_REPARANDUM", "B_CUE", "I_CUE",
)
PUNCT_NAMES = (
    "KEEP_RAW", "STRIP_PUNCT", "SET_COMMA", "SET_PERIOD",
    "SET_QUESTION", "SET_EXCLAMATION", "SET_COLON",
    "SET_NEWLINE", "SET_BULLET",
)
CASE_NAMES = ("KEEP_RAW", "CAP_FIRST", "LOWER_FIRST", "ALL_CAPS")
SPAN_NAMES = (
    "O", "B_NUMBER", "I_NUMBER", "B_EMAIL", "I_EMAIL",
    "B_URL", "I_URL", "B_CODE", "I_CODE", "B_UNIT", "I_UNIT",
)
HEAD_WIDTHS = (15, 64, 64, 4, 11)
SPAN_KINDS = ("NUMBER", "EMAIL", "URL", "CODE", "UNIT")
PREFIX_TOKENS = ("<asr:qwen3>", "<asr:parakeet>", "<asr:apple>", "<style:prose>", "<style:casual>")

DETECT_SKIP_REASON = "dictation language is Detect automatically; cleanup runs on English only"

# Action categories
ACT_KEEP = 0
ACT_DELETE_OPENER = 1
ACT_DELETE_FILLER = 2
ACT_DELETE_RESTART = 3
ACT_DELETE_CORRECTION = 4

_NEGATIONS = frozenset({
    "no", "not", "never", "none", "nothing", "nobody", "cannot", "neither", "nor", "without",
})
_QUOTATIVE_LEFT = frozenset({
    "am", "is", "are", "was", "were", "be", "been",
    "i'm", "he's", "she's", "it's", "we're", "they're", "you're",
    "say", "says", "said", "go", "goes", "went",
})
_QUOTATIVE_RIGHT = frozenset({
    "i", "we", "you", "he", "she", "they", "it",
    "let's", "wait", "stop", "hey", "wow", "oh", "what", "why", "how",
})
_SUBORDINATORS = frozenset({"when", "whenever", "what", "whatever", "if"})


@dataclass(frozen=True)
class DecodeConfig:
    keep_bias: float = 0.2
    min_span_prob: float = 0.5
    min_punct_edit_prob: float = 0.95
    min_nonseam_punct_edit_prob: float = 0.85
    min_case_edit_prob: float = 0.95
    delete_openers: bool = False
    use_itn: bool = True


@dataclass(frozen=True)
class RuntimeConfig:
    max_seq_len: int
    action_start: np.ndarray  # [15] float64
    action_end: np.ndarray    # [15] float64
    action_trans: np.ndarray  # [15, 15] float64
    punct_weight: np.ndarray  # [9, 131] float32
    punct_bias: np.ndarray    # [9] float32
    prefix_tokens: bool
    decode: DecodeConfig
    decode_by_asr: dict[str, DecodeConfig]
    expected_folded_matmuls: int | None = None

    def decode_for(self, asr: str) -> DecodeConfig:
        return self.decode_by_asr.get(asr, self.decode)


@dataclass(frozen=True)
class Atom:
    core: str
    trailing_sep: str


@dataclass(frozen=True)
class Atoms:
    leading: str
    items: list[Atom]

    def model_words(self) -> list[str]:
        return [f"{atom.core}{atom.trailing_sep.rstrip()}" for atom in self.items]


@dataclass(frozen=True)
class CleanupResult:
    text: str
    applied: bool
    latency_ms: int
    fallback: str | None = None
    changed: bool = False


def english_only_language(languages: tuple[str, ...] | list[str]) -> bool:
    if len(languages) != 1:
        return False
    primary = languages[0].strip().replace("_", "-").partition("-")[0].lower()
    return primary in ("en", "english")


def is_detect_language(languages: tuple[str, ...] | list[str]) -> bool:
    return len(languages) == 0 or (len(languages) == 1 and languages[0].strip().lower() in ("", "auto"))


def _parse_decode(raw: dict | None) -> DecodeConfig:
    if not raw:
        return DecodeConfig()
    defaults = DecodeConfig()
    cfg = DecodeConfig(
        keep_bias=float(raw.get("keep_bias", defaults.keep_bias)),
        min_span_prob=float(raw.get("min_span_prob", defaults.min_span_prob)),
        min_punct_edit_prob=float(raw.get("min_punct_edit_prob", defaults.min_punct_edit_prob)),
        min_nonseam_punct_edit_prob=float(raw.get("min_nonseam_punct_edit_prob", defaults.min_nonseam_punct_edit_prob)),
        min_case_edit_prob=float(raw.get("min_case_edit_prob", defaults.min_case_edit_prob)),
        delete_openers=bool(raw.get("delete_openers", defaults.delete_openers)),
        use_itn=bool(raw.get("use_itn", defaults.use_itn)),
    )
    if not math.isfinite(cfg.keep_bias):
        raise ValueError("cleanup v3 keep_bias must be finite")
    for prob in (cfg.min_span_prob, cfg.min_punct_edit_prob, cfg.min_nonseam_punct_edit_prob, cfg.min_case_edit_prob):
        if not math.isfinite(prob) or not (0.0 <= prob <= 1.0):
            raise ValueError("cleanup v3 thresholds must be finite probabilities in [0, 1]")
    return cfg


def parse_runtime_config(text: str) -> RuntimeConfig:
    try:
        data = json.loads(text)
    except Exception as exc:
        raise ValueError(f"invalid cleanup v3 runtime.json: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 3:
        raise ValueError("cleanup v3 requires schema_version 3")
    try:
        raw_max = data["max_seq_len"]
        if isinstance(raw_max, bool) or not isinstance(raw_max, int):
            raise ValueError("cleanup v3 max_seq_len must be an integer")
        max_seq_len = raw_max
        if not (5 <= max_seq_len <= 512):
            raise ValueError("cleanup v3 max_seq_len must be in 5..512")

        schema = data.get("schema")
        heads = schema.get("heads") if isinstance(schema, dict) else None
        if not isinstance(heads, dict):
            raise ValueError("cleanup v3 schema.heads must be an object")
        for name, expected in (
            ("action", ACTION_NAMES),
            ("punct_edit", PUNCT_NAMES),
            ("case_edit", CASE_NAMES),
            ("span", SPAN_NAMES),
        ):
            raw_head = heads.get(name)
            if not isinstance(raw_head, list) or tuple(raw_head) != expected:
                raise ValueError(f"cleanup v3 {name} labels do not match decoder")

        crf = data["action_crf"]
        if not isinstance(crf, dict):
            raise ValueError("invalid cleanup v3 action_crf")
        start = np.asarray(crf["start"], dtype=np.float64)
        end = np.asarray(crf["end"], dtype=np.float64)
        trans = np.asarray(crf["trans"], dtype=np.float64)
        if start.shape != (15,) or end.shape != (15,) or trans.shape != (15, 15):
            raise ValueError("invalid cleanup v3 action_crf shape")
        if not (np.isfinite(start).all() and np.isfinite(end).all() and np.isfinite(trans).all()):
            raise ValueError("non-finite cleanup v3 action_crf weights")

        pair = data["punct_pair"]
        if not isinstance(pair, dict):
            raise ValueError("invalid cleanup v3 punct_pair")
        weight = np.asarray(pair["weight"], dtype=np.float32)
        bias = np.asarray(pair["bias"], dtype=np.float32)
        if weight.shape != (9, 131) or bias.shape != (9,):
            raise ValueError("invalid cleanup v3 punct_pair shape")
        if not (np.isfinite(weight).all() and np.isfinite(bias).all()):
            raise ValueError("non-finite cleanup v3 punct_pair weights")

        raw_decode = data.get("decode")
        if raw_decode is not None and not isinstance(raw_decode, dict):
            raise ValueError("cleanup v3 decode must be an object")
        base_decode = _parse_decode(raw_decode)
        raw_by_asr = data.get("decode_by_asr") or {}
        if not isinstance(raw_by_asr, dict):
            raise ValueError("cleanup v3 decode_by_asr must be an object")
        by_asr = {}
        for k, v in raw_by_asr.items():
            if not isinstance(v, dict):
                raise ValueError("cleanup v3 decode_by_asr entry must be an object")
            by_asr[k] = _parse_decode(v)
        raw_folds = data.get("expected_folded_matmuls")
        expected_folds: int | None = None
        if raw_folds is not None:
            if isinstance(raw_folds, bool) or not isinstance(raw_folds, int) or raw_folds < 0:
                raise ValueError("cleanup v3 expected_folded_matmuls must be a non-negative integer")
            expected_folds = raw_folds
    except ValueError:
        raise
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"invalid cleanup v3 runtime.json: {exc}") from exc
    return RuntimeConfig(
        max_seq_len=max_seq_len,
        action_start=start,
        action_end=end,
        action_trans=trans,
        punct_weight=weight,
        punct_bias=bias,
        prefix_tokens=bool(data.get("prefix_tokens", False)),
        decode=base_decode,
        decode_by_asr=by_asr,
        expected_folded_matmuls=expected_folds,
    )


# --- Lossless Atomizer (exact port of hex-dev/src/dictation/cleanup/v2/atoms.rs) ---

def atomize(text: str) -> Atoms:
    n = len(text)
    pos = 0
    while pos < n and text[pos].isspace():
        pos += 1
    leading = text[:pos]
    items: list[Atom] = []
    while pos < n:
        start = pos
        end = pos
        while end < n and not text[end].isspace():
            end += 1
        token = text[pos:end]
        opaque = ("://" in token) or ("@" in token) or token.startswith("--")
        if opaque:
            pos = end
        else:
            ch = text[pos]
            pos += 1
            if not is_cjk_char(ch):
                while pos < end:
                    c = text[pos]
                    if is_cjk_char(c) or c in ("—", "–") or text.startswith("--", pos):
                        break
                    pos += 1
        core_end = pos
        while pos < n:
            c = text[pos]
            if c.isspace() or c in ("—", "–"):
                pos += 1
            elif pos == core_end and text.startswith("--", pos):
                pos += 2
            else:
                break
        items.append(Atom(text[start:core_end], text[core_end:pos]))
    return Atoms(leading, items)


# --- Hard-constrained CRF Viterbi & Exact Joint-Span Posterior Gating (crf.rs) ---

_VALID_STARTS = frozenset({0, 1, 3, 4, 7, 8, 11})
_FORBIDDEN_ENDS = frozenset({4, 5, 8, 9, 11, 12})


def _action_allowed(i: int, j: int) -> bool:
    if i in (4, 5):
        return j in (5, 6)
    if i in (8, 9):
        return j in (9, 10)
    if i in (11, 12):
        return j in (12, 13)
    if i in (1, 2):
        return j == 2 or j in _VALID_STARTS
    if i in (13, 14):
        return j == 14 or j in _VALID_STARTS
    return j in _VALID_STARTS


def _build_action_crf(config: RuntimeConfig, keep_bias: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    neg = -np.inf
    start = np.full(15, neg, dtype=np.float64)
    for j in _VALID_STARTS:
        start[j] = config.action_start[j] - (keep_bias if j != 0 else 0.0)
    end = config.action_end.copy()
    for j in _FORBIDDEN_ENDS:
        end[j] = neg
    trans = np.full((15, 15), neg, dtype=np.float64)
    for i in range(15):
        for j in range(15):
            if _action_allowed(i, j):
                trans[i, j] = config.action_trans[i, j] - (keep_bias if (i == 0 and j != 0) else 0.0)
    return start, end, trans


def _build_span_crf() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    start = np.zeros(11, dtype=np.float64)
    end = np.zeros(11, dtype=np.float64)
    trans = np.zeros((11, 11), dtype=np.float64)
    for j in range(2, 11, 2):
        start[j] = -np.inf
        for i in range(11):
            if i != j and i != j - 1:
                trans[i, j] = -np.inf
    return start, end, trans


_SPAN_CRF = _build_span_crf()


def _logsumexp_1d(arr: np.ndarray) -> float:
    m = float(np.max(arr))
    if not math.isfinite(m):
        return -math.inf
    return m + math.log(float(np.sum(np.exp(arr - m))))


def _logsumexp_axis0(mat: np.ndarray) -> np.ndarray:
    m = np.max(mat, axis=0)
    out = np.full_like(m, -np.inf)
    valid = np.isfinite(m)
    if np.any(valid):
        out[valid] = m[valid] + np.log(np.sum(np.exp(mat[:, valid] - m[valid]), axis=0))
    return out


def _logsumexp_axis1(mat: np.ndarray) -> np.ndarray:
    m = np.max(mat, axis=1)
    out = np.full_like(m, -np.inf)
    valid = np.isfinite(m)
    if np.any(valid):
        out[valid] = m[valid] + np.log(np.sum(np.exp(mat[valid] - m[valid, None]), axis=1))
    return out


def _crf_viterbi(start: np.ndarray, end: np.ndarray, trans: np.ndarray, emissions: np.ndarray) -> list[int]:
    n, k = emissions.shape
    if n == 0:
        return []
    prev = start + emissions[0]
    back = np.zeros((n, k), dtype=np.int32)
    for t in range(1, n):
        scores = prev[:, None] + trans
        best = np.argmax(scores, axis=0)
        back[t] = best
        prev = scores[best, np.arange(k)] + emissions[t]
    path = [0] * n
    path[-1] = int(np.argmax(prev + end))
    for t in range(n - 1, 0, -1):
        path[t - 1] = int(back[t, path[t]])
    return path


def _crf_posteriors(
    start: np.ndarray, end: np.ndarray, trans: np.ndarray, emissions: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, float] | None:
    n, k = emissions.shape
    if n == 0:
        return None
    alpha = np.full((n, k), -np.inf, dtype=np.float64)
    alpha[0] = start + emissions[0]
    for t in range(1, n):
        alpha[t] = emissions[t] + _logsumexp_axis0(alpha[t - 1][:, None] + trans)
    beta = np.full((n, k), -np.inf, dtype=np.float64)
    beta[n - 1] = end
    for t in range(n - 2, -1, -1):
        beta[t] = _logsumexp_axis1(trans + emissions[t + 1][None, :] + beta[t + 1][None, :])
    z = _logsumexp_1d(alpha[n - 1] + end)
    if not math.isfinite(z):
        return None
    return alpha, beta, z


def decode_action_states(config: RuntimeConfig, action_logits: np.ndarray, decode: DecodeConfig) -> list[int]:
    emissions = action_logits.astype(np.float64, copy=True)
    if not decode.delete_openers:
        emissions[:, 1] = -np.inf
        emissions[:, 2] = -np.inf
    start, end, trans = _build_action_crf(config, decode.keep_bias)
    path = _crf_viterbi(start, end, trans, emissions)
    if not path:
        return path
    post = _crf_posteriors(start, end, trans, emissions)
    if post is None:
        return [0] * len(path)
    alpha, beta, z = post
    n = len(path)
    a = 0
    while a < n:
        if path[a] == 0:
            a += 1
            continue
        b = a
        while b < n and path[b] != 0:
            b += 1
        restricted = alpha[a].copy()
        restricted[0] = -np.inf
        for t in range(a + 1, b):
            restricted = emissions[t] + _logsumexp_axis0(restricted[:, None] + trans)
            restricted[0] = -np.inf
        mass = _logsumexp_1d(restricted[1:] + beta[b - 1, 1:])
        if math.exp(mass - z) < decode.min_span_prob:
            for t in range(a, b):
                path[t] = 0
        a = b
    return path


def decode_span_states(span_logits: np.ndarray, floor: float) -> list[int]:
    start, end, trans = _SPAN_CRF
    emissions = span_logits.astype(np.float64, copy=False)
    path = _crf_viterbi(start, end, trans, emissions)
    if not path:
        return path
    post = _crf_posteriors(start, end, trans, emissions)
    if post is None:
        return [0] * len(path)
    alpha, beta, z = post
    n = len(path)
    a = 0
    while a < n:
        if path[a] % 2 == 0:
            path[a] = 0
            a += 1
            continue
        inside = path[a] + 1
        b = a + 1
        internal = 0.0
        while b < n and path[b] == inside:
            internal += float(trans[path[b - 1], inside]) + float(emissions[b, inside])
            b += 1
        mass = float(alpha[a, path[a]]) + internal + float(beta[b - 1, path[b - 1]])
        if math.exp(mass - z) < floor:
            for t in range(a, b):
                path[t] = 0
        a = b
    return path


def state_to_action(state: int) -> int:
    if state == 0:
        return ACT_KEEP
    if state in (1, 2):
        return ACT_DELETE_OPENER
    if 3 <= state <= 6:
        return ACT_DELETE_FILLER
    if 7 <= state <= 10:
        return ACT_DELETE_RESTART
    return ACT_DELETE_CORRECTION


# --- Permanent Safety Kernel (exact port of safety.rs & guard.rs) ---

def _bare_term(word: str) -> str:
    lowered = normalize("NFC", word.lower())
    start = 0
    end = len(lowered)
    while start < end and not (lowered[start].isalnum() or lowered[start] in ("_", "$", "#")):
        start += 1
    while end > start and not (lowered[end - 1].isalnum() or lowered[end - 1] in ("_", "%")):
        end -= 1
    return lowered[start:end]


def build_protected_terms(vocabulary: tuple[str, ...] | list[str]) -> frozenset[str]:
    terms: set[str] = set()
    for entry in vocabulary:
        for piece in entry.split():
            bare = _bare_term(piece)
            if len(bare) >= 2:
                terms.add(bare)
    return frozenset(terms)


def surface_locked(word: str) -> bool:
    if any(is_cjk_char(c) for c in word):
        return True
    if any(c in "。、，！？：；@/\\_`" or c == "-" for c in word) or word.startswith("--"):
        return True
    if any(c.isnumeric() for c in word):
        bare = norm_word(word)
        if not bare or not all(c.isascii() and c.isdigit() for c in bare):
            return True
    if any(a.islower() and b.isupper() for a, b in zip(word, word[1:])):
        return True
    if "." in word and sum(1 for p in word.split(".") if any(c.isalnum() for c in p)) > 1:
        return True
    return False


def case_locked(word: str) -> bool:
    return surface_locked(word) or any(c.isnumeric() for c in word)


def _is_protected(word: str, terms: frozenset[str]) -> bool:
    bare = norm_word(word).replace("’", "'")
    return (
        _bare_term(word) in terms
        or case_locked(word)
        or any(is_cjk_char(c) for c in word)
        or "-" in word
        or bare in _NEGATIONS
        or bare.endswith("n't")
    )


def _is_quotative(words: list[str], i: int) -> bool:
    if i == 0 or i + 1 == len(words) or norm_word(words[i]) != "like":
        return False
    left = norm_word(words[i - 1]).replace("’", "'")
    right = norm_word(words[i + 1]).replace("’", "'")
    return left in _QUOTATIVE_LEFT and (
        words[i + 1].startswith(('"', "“", "‘")) or right in _QUOTATIVE_RIGHT
    )


def _is_subordinate_i_mean(words: list[str], actions: list[int], i: int) -> bool:
    return (
        i > 0
        and i + 1 < len(words)
        and actions[i] == ACT_DELETE_FILLER
        and actions[i + 1] == ACT_DELETE_FILLER
        and norm_word(words[i]) == "i"
        and norm_word(words[i + 1]) == "mean"
        and bool(words[i - 1])
        and words[i - 1][-1].isalnum()
        and norm_word(words[i - 1]) in _SUBORDINATORS
    )


def _code_atom_mask(atoms: Atoms) -> list[bool]:
    """Mark every atom that belongs to a fenced ``` or matched inline ` code span."""
    n = len(atoms.items)
    mask = [False] * n
    if not any("`" in a.core for a in atoms.items):
        return mask
    in_fence = False
    in_inline = False
    for idx, atom in enumerate(atoms.items):
        core = atom.core
        tok_code = in_fence or in_inline
        j = 0
        m = len(core)
        while j < m:
            if core.startswith("```", j):
                tok_code = True
                in_fence = not in_fence
                in_inline = False
                j += 3
                continue
            if core[j] == "`" and not in_fence:
                tok_code = True
                if in_inline:
                    in_inline = False
                else:
                    # Check whether a closing backtick exists later on this line.
                    has_close = ("`" in core[j + 1:]) or any("`" in atoms.items[k].core for k in range(idx + 1, n))
                    if has_close:
                        in_inline = True
            j += 1
        mask[idx] = tok_code
    return mask


def enforce_safety(
    words: list[str],
    actions: list[int],
    paired: list[bool],
    terms: frozenset[str],
    *,
    locked_mask: list[bool] | None = None,
) -> int:
    restored = 0
    n = len(actions)
    start = 0
    while start < n:
        if actions[start] == ACT_KEEP:
            start += 1
            continue
        end = start
        while end < n and actions[end] != ACT_KEEP:
            end += 1
        repeat_end = None
        for split in range(end, start, -1):
            span_len = split - start
            if (
                end + span_len <= n
                and all(actions[k] == ACT_DELETE_FILLER for k in range(split, end))
                and all(actions[k] == ACT_KEEP for k in range(end, end + span_len))
                and all(
                    norm_word(words[start + k]) != "" and norm_word(words[start + k]) == norm_word(words[end + k])
                    for k in range(span_len)
                )
                and not (span_len == 1 and norm_word(words[start]) in ("no", "not", "never"))
            ):
                repeat_end = split
                break
        veto = any(
            (locked_mask is not None and locked_mask[i])
            or (_is_quotative(words, i) and actions[i] == ACT_DELETE_FILLER)
            or (
                not paired[i]
                and not (repeat_end is not None and i < repeat_end)
                and _is_protected(words[i], terms)
            )
            for i in range(start, end)
        )
        if veto:
            for i in range(start, end):
                actions[i] = ACT_KEEP
            restored += end - start
        else:
            for i in range(start, end):
                if _is_subordinate_i_mean(words, actions, i):
                    actions[i] = ACT_KEEP
                    actions[i + 1] = ACT_KEEP
                    restored += 2
        start = end
    if n > 0 and all(a != ACT_KEEP for a in actions):
        for i in range(n):
            actions[i] = ACT_KEEP
        restored += n
    return restored


# --- Renderer (exact port of hex-dev/src/dictation/cleanup/v2/v3/render.rs) ---

def _softmax_winner(logits: np.ndarray, floor: float) -> int:
    peak = float(np.max(logits))
    if not math.isfinite(peak):
        return 0
    best = int(np.argmax(logits))
    total = float(np.sum(np.exp(logits.astype(np.float64) - peak)))
    return best if (1.0 / total) >= floor else 0


def _apply_casing(raw: str, edit: int) -> str:
    if not raw or edit == 0:
        return raw
    if edit == 1:
        return raw[0].upper() + raw[1:]
    if edit == 2:
        return raw[0].lower() + raw[1:]
    if edit == 3:
        return raw.upper()
    return raw


def _apply_punctuation(core: str, sep: str, edit: int, nxt: str | None) -> tuple[str, str]:
    if edit == 0 or (nxt is None and edit in (7, 8)):
        return core, sep
    end = len(core.rstrip("\"'”’)]}"))
    bare = core[:end].rstrip(",.?!;:—–")
    mark = {2: ",", 3: ".", 4: "?", 5: "!", 6: ":"}.get(edit, "")
    out = f"{bare}{mark}{core[end:]}"
    gap = "".join(c for c in sep if c not in ("—", "–", "-"))
    if edit == 7:
        gap = "\n"
    elif edit == 8:
        gap = "\n- "
    elif not gap and sep and nxt is not None and not is_cjk_char(nxt[0]) and not (bare and is_cjk_char(bare[-1])):
        gap = " "
    return out, gap


def render_v3(
    atoms: Atoms,
    left_proj: np.ndarray,   # [N, 64]
    right_proj: np.ndarray,  # [N, 64]
    case_logits: np.ndarray, # [N, 4]
    actions: list[int],
    spans: list[int],
    config: RuntimeConfig,
    asr: str,
    *,
    code_mask: list[bool] | None = None,
) -> str:
    decode = config.decode_for(asr)
    punctuated = asr != "parakeet"
    if code_mask is None:
        code_mask = _code_atom_mask(atoms)
    kept = [i for i, a in enumerate(actions) if a == ACT_KEEP]
    out: list[str] = [atoms.leading]
    m = 0
    n_kept = len(kept)
    n_all = len(actions)
    while m < n_kept:
        start = kept[m]
        i = start
        core = atoms.items[i].core
        consumed = 1
        if decode.use_itn and spans[i] % 2 == 1:
            end = i + 1
            while end < n_all and spans[end] == spans[i] + 1:
                end += 1
            kind = SPAN_KINDS[(spans[i] - 1) // 2]
            if (
                all(actions[k] == ACT_KEEP for k in range(i, end))
                and not any(code_mask[k] or surface_locked(atoms.items[k].core) for k in range(i, end))
            ):
                formatted = format_itn_span(kind, [atoms.items[k].core for k in range(i, end)])
                if formatted is not None:
                    core = formatted
                    consumed = end - i
                    i = end - 1
        atom = atoms.items[i]
        nxt = kept[m + consumed] if (m + consumed) < n_kept else None
        right_idx = nxt if nxt is not None else n_all
        seam = right_idx > i + 1

        features = np.zeros(131, dtype=np.float32)
        features[:64] = left_proj[i]
        if nxt is not None:
            features[64:128] = right_proj[nxt]
        features[128] = 1.0 if seam else 0.0
        features[129] = 1.0 if (
            atom.core.endswith(",") or "—" in atom.trailing_sep or "–" in atom.trailing_sep or "--" in atom.trailing_sep
        ) else 0.0
        features[130] = 1.0 if any(
            atoms.items[k].core.rstrip("\"'”’)]}").endswith((".", "?", "!"))
            for k in range(i + 1, right_idx)
        ) else 0.0

        scores = config.punct_bias + config.punct_weight @ features
        raw_punct = (
            atom.core.rstrip("\"'”’)]}").endswith((",", ".", "?", "!", ";", ":"))
            or "—" in atom.trailing_sep
            or "–" in atom.trailing_sep
            or "--" in atom.trailing_sep
        )
        for edit in range(1, 9):
            if punctuated:
                allowed = (seam or raw_punct) and (1 <= edit <= 4)
            else:
                allowed = seam or (not raw_punct and (2 <= edit <= 4))
            if not allowed or (nxt is None and edit in (7, 8)):
                scores[edit] = -np.inf

        locked = (
            surface_locked(core)
            or any(code_mask[k] or surface_locked(atoms.items[k].core) for k in range(start, i + 1))
        )
        if locked:
            punct = 0
        else:
            floor = decode.min_nonseam_punct_edit_prob if (punctuated and not seam) else decode.min_punct_edit_prob
            punct = _softmax_winner(scores, floor)

        if case_locked(core) or any(code_mask[k] or case_locked(atoms.items[k].core) for k in range(start, i + 1)):
            case_edit = 0
        else:
            case_edit = _softmax_winner(case_logits[start], decode.min_case_edit_prob)
            if m == 0 and start > 0 and case_edit != 3 and atoms.items[0].core and atoms.items[0].core[0].isupper():
                case_edit = 1

        core = _apply_casing(core, case_edit)
        trailing = atoms.items[-1].trailing_sep if (nxt is None and seam) else atom.trailing_sep
        nxt_core = atoms.items[nxt].core if nxt is not None else None
        core, sep = _apply_punctuation(core, trailing, punct, nxt_core)
        out.append(core)
        out.append(sep)
        m += consumed

    rendered = "".join(out)
    return format_clock_text(rendered) if decode.use_itn else rendered


def decode_and_render_line(
    line: str,
    action_logits: np.ndarray,
    left_proj: np.ndarray,
    right_proj: np.ndarray,
    case_logits: np.ndarray,
    span_logits: np.ndarray,
    config: RuntimeConfig,
    *,
    asr: str = "qwen3",
    protected_terms: frozenset[str] = frozenset(),
    vocabulary: tuple[str, ...] = (),
) -> str:
    atoms = atomize(line)
    if len(atoms.items) != len(action_logits):
        raise ValueError("cleanup v3 atom count mismatch")
    code_mask = _code_atom_mask(atoms)
    decode = config.decode_for(asr)
    states = decode_action_states(config, action_logits, decode)
    spans = decode_span_states(span_logits, decode.min_span_prob)
    actions = [state_to_action(s) for s in states]
    paired = [s >= 11 for s in states]
    words = [a.core for a in atoms.items]
    enforce_safety(words, actions, paired, protected_terms, locked_mask=code_mask)
    rendered = render_v3(
        atoms, left_proj, right_proj, case_logits, actions, spans, config, asr, code_mask=code_mask,
    )
    return join_compound_vocabulary(rendered, vocabulary)


def finish_cleaned_text(text: str, vocabulary: tuple[str, ...] = ()) -> str:
    text = normalize_mixed_dot_emails(text)
    text = normalize_developer_tokens(text)
    return apply_english_casing(text, vocabulary)


# --- Tokenizer & Overlapping Window Stitching ---

class WindowTokenizer:
    def __init__(self, tokenizer_path: Path, config: RuntimeConfig):
        from tokenizers import Tokenizer

        tok = Tokenizer.from_file(str(tokenizer_path))
        tok.no_padding()
        tok.no_truncation()
        self._tok = tok
        cls_id = tok.token_to_id("[CLS]")
        sep_id = tok.token_to_id("[SEP]")
        if cls_id is None or sep_id is None:
            raise ValueError("cleanup tokenizer missing [CLS] or [SEP]")
        self.cls_id = int(cls_id)
        self.sep_id = int(sep_id)
        self.prefix_ids: dict[str, int] = {}
        if config.prefix_tokens:
            for name in PREFIX_TOKENS:
                tid = tok.token_to_id(name)
                if tid is None:
                    raise ValueError(f"cleanup tokenizer lacks special token {name}")
                self.prefix_ids[name] = int(tid)
        self.config = config

    def windows(
        self, words: list[str], asr: str, casual: bool, overlap: int = 16, *, max_len: int = 512,
    ) -> list[tuple[int, list[int], list[int]]]:
        """Returns list of (start_word_idx, input_ids, first_subtoken_positions)."""
        prefix: list[int] = []
        if self.config.prefix_tokens:
            prefix = [
                self.prefix_ids[f"<asr:{asr}>"],
                self.prefix_ids["<style:casual>" if casual else "<style:prose>"],
            ]
        max_tokens = min(self.config.max_seq_len, max_len)
        room = max(1, max_tokens - 2 - len(prefix))
        encoded: list[list[int]] = []
        for word in words:
            ids = self._tok.encode(normalize("NFC", word), add_special_tokens=False).ids[:room]
            encoded.append(ids)
        result: list[tuple[int, list[int], list[int]]] = []
        start = 0
        total = len(words)
        while start < total:
            ids = [self.cls_id, *prefix]
            first: list[int] = []
            end = start
            used = 0
            while end < total and used + len(encoded[end]) <= room:
                first.append(len(ids))
                ids.extend(encoded[end])
                used += len(encoded[end])
                end += 1
            ids.append(self.sep_id)
            result.append((start, ids, first))
            if end == total:
                break
            step_back = min(overlap, max(0, (end - start) - 1))
            start = max(start + 1, end - step_back)
        return result


# --- Model Installation & Discovery ---

def _torch_available() -> bool:
    try:
        import torch  # noqa: F401
        return True
    except Exception:
        return False


def discover_helper_binary() -> Path | None:
    if sys.platform != "darwin":
        return None
    override = os.environ.get("JARO_CLEANUP_TAGGER_BIN", "").strip()
    if override:
        path = Path(override)
        return path if path.is_file() and os.access(path, os.X_OK) else None
    candidates = (
        Path(__file__).resolve().parents[2] / "Helpers" / "jard-cleanup-tagger",
        WORKSPACE_ROOT / "desktop" / "zig-out" / "bin" / "jard-cleanup-tagger",
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def platform_backend(helper: Path | None = None) -> str | None:
    """Return the preferred inference backend for this machine ('coreml', 'onnx', or None)."""
    if sys.platform == "darwin" and (helper if helper is not None else discover_helper_binary()) is not None:
        return "coreml"
    if _torch_available():
        return "onnx"
    return None


def artifact_spec(backend: str | None = None) -> tuple[str, int, str, str]:
    """Return (asset_name, size_bytes, sha256, download_url) for the selected backend."""
    kind = backend or platform_backend() or ("coreml" if sys.platform == "darwin" else "onnx")
    if kind == "coreml":
        asset, size, sha = ARTIFACT_MACOS_ASSET, ARTIFACT_MACOS_BYTES, ARTIFACT_MACOS_SHA256
    else:
        asset, size, sha = ARTIFACT_ONNX_ASSET, ARTIFACT_ONNX_BYTES, ARTIFACT_ONNX_SHA256
    url = f"https://github.com/anomalyco/hex/releases/download/{ARTIFACT_TAG}/{asset}"
    return asset, size, sha, url


def model_folder(library: Path) -> tuple[Path, bool]:
    override = os.environ.get("JARO_CLEANUP_MODEL_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve(), False
    return library / "models" / ARTIFACT_ROOT, True


def detect_installed_backend(
    folder: Path,
    *,
    require_pin: bool = True,
    helper: Path | None = None,
) -> str | None:
    """Return 'coreml' or 'onnx' if a validated, runnable schema-3 bundle exists in folder."""
    if not (folder / "tokenizer.json").is_file():
        return None
    try:
        parse_runtime_config((folder / "runtime.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    pin = ""
    if require_pin:
        try:
            pin = (folder / ".pin").read_text(encoding="utf-8").strip()
        except Exception:
            return None

    resolved_helper = helper if helper is not None else discover_helper_binary()
    if (
        sys.platform == "darwin"
        and resolved_helper is not None
        and (folder / "CleanupTaggerV3.mlpackage").is_dir()
        and (not require_pin or pin == ARTIFACT_MACOS_SHA256)
    ):
        return "coreml"
    if (
        (folder / "cleanup_tagger_v3.int8.onnx").is_file()
        and _torch_available()
        and (not require_pin or pin == ARTIFACT_ONNX_SHA256)
    ):
        return "onnx"
    return None


def is_model_installed(
    folder: Path,
    *,
    require_pin: bool = True,
    helper: Path | None = None,
) -> bool:
    return detect_installed_backend(folder, require_pin=require_pin, helper=helper) is not None


def _unpack_verified_zip(archive_path: Path, staging_dir: Path) -> Path:
    total_bytes = 0
    with zipfile.ZipFile(archive_path) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError("cleanup archive contains too many entries")
        for info in infos:
            parts = Path(info.filename).parts
            if not parts or parts[0] != ARTIFACT_ROOT or ".." in parts or Path(info.filename).is_absolute():
                raise ValueError(f"unexpected archive entry: {info.filename}")
            # Reject symlinks (Unix mode 0o120000)
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError("cleanup archive contains a symlink")
            total_bytes += info.file_size
            if total_bytes > MAX_ZIP_UNPACKED_BYTES:
                raise ValueError("cleanup archive exceeds unpacked size limit")
        zf.extractall(staging_dir)
    extracted = staging_dir / ARTIFACT_ROOT
    if not extracted.is_dir():
        raise ValueError("cleanup archive missing root folder")
    return extracted


def download_model(library: Path, *, backend: str | None = None) -> Path:
    selected = backend or platform_backend()
    if selected is None:
        raise RuntimeError("No supported cleanup inference backend is available on this platform.")
    asset, size, sha, url = artifact_spec(selected)

    models_dir = library / "models"
    models_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    build_tools = str(WORKSPACE_ROOT / "desktop" / "build-tools")
    if build_tools not in sys.path:
        sys.path.insert(0, build_tools)
    from model_setup import fetch, install_lock, valid

    target = models_dir / ARTIFACT_ROOT
    item = {"file": asset, "size": size, "sha256": sha, "url": url}
    with install_lock(models_dir / ".cleanup-v3.install.lock"):
        if detect_installed_backend(target, require_pin=True) == selected:
            return target
        partial = models_dir / f"{asset}.partial"
        if partial.is_file() and partial.stat().st_size > size:
            partial.unlink(missing_ok=True)
        if not valid(partial, item):
            fetch(item, partial, lambda _size: None)
        if not valid(partial, item):
            partial.unlink(missing_ok=True)
            raise ValueError("Checksum mismatch for CleanupTaggerV3.1.")
        staging = Path(tempfile.mkdtemp(prefix=".cleanup-v3.unpack-", dir=models_dir))
        try:
            extracted = _unpack_verified_zip(partial, staging)
            (extracted / ".pin").write_text(sha, encoding="utf-8")
            if detect_installed_backend(extracted, require_pin=True) != selected:
                raise ValueError("CleanupTaggerV3.1 bundle failed validation.")
            if target.exists():
                shutil.rmtree(target)
            os.replace(extracted, target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            partial.unlink(missing_ok=True)
    return target


# --- Warm Worker Manager ---

async def _predict_coreml_proc(
    proc: asyncio.subprocess.Process,
    input_ids: list[int],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    if proc.returncode is not None or proc.stdin is None or proc.stdout is None:
        raise RuntimeError("Cleanup worker is not running.")
    t = len(input_ids)
    payload = _U32.pack(t) + np.asarray(input_ids, dtype="<i4").tobytes()
    proc.stdin.write(payload)
    await proc.stdin.drain()
    (err_len,) = _U32.unpack(await proc.stdout.readexactly(_U32.size))
    if err_len != 0:
        msg = (await proc.stdout.readexactly(err_len)).decode("utf-8", errors="replace")
        raise RuntimeError(msg)
    outputs: list[np.ndarray] = []
    for width in HEAD_WIDTHS:
        raw = await proc.stdout.readexactly(t * width * 4)
        arr = np.frombuffer(raw, dtype="<f4").reshape(t, width)
        if not np.isfinite(arr).all():
            raise RuntimeError("cleanup model returned non-finite logits")
        outputs.append(arr)
    return outputs[0], outputs[1], outputs[2], outputs[3], outputs[4]


async def _terminate_proc(proc: asyncio.subprocess.Process, *, force: bool = False) -> None:
    with suppress(OSError):
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
    if force:
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(Exception):
            await proc.wait()


class SpeechCleanupManager:
    """Manages on-demand model installation and the warm Core ML / ONNX tagger."""

    def __init__(self, library: Path):
        self.library = Path(library)
        self._downloading: asyncio.Task | None = None
        self._warming: asyncio.Task | None = None
        self._last_failure: float | None = None
        self._error: bool = False
        self._load_error: tuple[float, str] | None = None
        self._worker: asyncio.subprocess.Process | None = None
        self._onnx_model: object | None = None
        self._onnx_inflight: asyncio.Future | None = None
        self._active_backend: str | None = None
        self._worker_gen = 0
        self._enabled = True
        self._enabled_gen = 0
        self._idle_handle: asyncio.TimerHandle | None = None
        self._config: RuntimeConfig | None = None
        self._tokenizer: WindowTokenizer | None = None
        self._reapers: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()

    def _helper(self) -> Path | None:
        return discover_helper_binary()

    def _folder(self) -> tuple[Path, bool]:
        return model_folder(self.library)

    def _backend(self) -> str | None:
        return platform_backend(self._helper())

    def _is_loaded(self) -> bool:
        if self._config is None or self._tokenizer is None:
            return False
        if self._active_backend == "coreml":
            return self._worker is not None and self._worker.returncode is None
        if self._active_backend == "onnx":
            return self._onnx_model is not None
        return False

    def status(self) -> str:
        folder, is_default = self._folder()
        helper = self._helper()
        if platform_backend(helper) is None:
            return "unavailable"
        if self._downloading is not None and not self._downloading.done():
            return "downloading"
        if detect_installed_backend(folder, require_pin=is_default, helper=helper) is not None:
            return "ready"
        if self._error:
            return "error"
        return "notInstalled"

    def prepare(self, *, retry: bool = False) -> str:
        self._enabled = True
        st = self.status()
        if st in ("unavailable", "ready", "downloading"):
            if st == "ready":
                self.warm()
            return st
        _, is_default = self._folder()
        if not is_default:
            return "notInstalled"
        if st == "error" and not retry:
            if self._last_failure is not None and (time.monotonic() - self._last_failure) < _RETRY_COOLDOWN_S:
                return "error"
        self._error = False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return st
        self._downloading = loop.create_task(self._run_download())
        return "downloading"

    async def _run_download(self) -> None:
        backend = self._backend()
        try:
            await asyncio.to_thread(download_model, self.library, backend=backend)
            self._error = False
            self._last_failure = None
            self._load_error = None
            logger.info("CleanupTaggerV3.1 installed (%s).", backend)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._error = True
            self._last_failure = time.monotonic()
            logger.warning("Failed to download CleanupTaggerV3.1.", exc_info=True)
            return
        finally:
            if self._downloading is asyncio.current_task():
                self._downloading = None
        # Clear _downloading BEFORE calling warm(), and only warm if cleanup is still enabled.
        if self._enabled:
            self.warm()

    def _ensure_warming_task(self) -> asyncio.Task | None:
        if self._is_loaded():
            return None
        if self._warming is not None and not self._warming.done():
            return self._warming
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        self._warming = loop.create_task(self._warm_worker())
        return self._warming

    def warm(self) -> bool:
        if not self._enabled or self.status() != "ready":
            return False
        self._load_error = None
        if self._is_loaded():
            return False
        return self._ensure_warming_task() is not None

    async def _warm_worker(self) -> None:
        try:
            async with self._start_lock:
                if not self._enabled or self._is_loaded():
                    return
                if self.status() != "ready":
                    return
                await self._start_worker()
                self._load_error = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._load_error = (time.monotonic(), str(exc) or "cleanup model failed to load")
            logger.debug("Background cleanup tagger warm-up failed.", exc_info=True)
        finally:
            if self._warming is asyncio.current_task():
                self._warming = None

    def _schedule_idle(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        if not self._is_loaded():
            return
        gen = self._worker_gen
        loop = asyncio.get_running_loop()
        self._idle_handle = loop.call_later(
            _WORKER_IDLE_S, lambda: loop.create_task(self._retire_worker(gen)),
        )

    async def _retire_worker(self, gen: int) -> None:
        async with self._lock:
            if gen == self._worker_gen and self._is_loaded():
                await self._stop_worker()

    def _detach_and_kill_worker_sync(self) -> None:
        """Immediately detach and kill a desynced Core ML worker while holding self._lock."""
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        proc, self._worker = self._worker, None
        self._onnx_model = None
        self._active_backend = None
        self._config = None
        self._tokenizer = None
        if proc is None:
            return
        with suppress(OSError):
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
        with suppress(ProcessLookupError):
            proc.kill()
        try:
            loop = asyncio.get_running_loop()
            reaper = loop.create_task(_terminate_proc(proc, force=True))
            self._reapers.add(reaper)
            reaper.add_done_callback(self._reapers.discard)
        except RuntimeError:
            pass

    async def _run_onnx_in_slot(self, fn, *args):
        """Serialize ONNX CPU work (both warm-up and foreground inference) onto one occupied slot."""
        while self._onnx_inflight is not None and not self._onnx_inflight.done():
            await asyncio.shield(self._onnx_inflight)
        task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        self._onnx_inflight = task

        def _clear(done: asyncio.Future) -> None:
            if self._onnx_inflight is done:
                self._onnx_inflight = None
            with suppress(BaseException):
                done.exception()

        task.add_done_callback(_clear)
        return await asyncio.shield(task)

    async def _start_worker(self) -> None:
        start_enabled_gen = self._enabled_gen
        folder, is_default = self._folder()
        helper = self._helper()
        backend = detect_installed_backend(folder, require_pin=is_default, helper=helper)
        if backend is None:
            raise RuntimeError("Cleanup model is not installed.")
        config = parse_runtime_config((folder / "runtime.json").read_text(encoding="utf-8"))
        tokenizer = await asyncio.to_thread(WindowTokenizer, folder / "tokenizer.json", config)
        max_len = 512 if backend == "coreml" else 256
        warm_ids = tokenizer.windows(_WARM_UP_TEXT.split(), "qwen3", False, max_len=max_len)[0][1]

        proc: asyncio.subprocess.Process | None = None
        onnx_model: object | None = None

        if backend == "coreml":
            assert helper is not None
            proc = await asyncio.create_subprocess_exec(
                str(helper), str(folder),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                async with asyncio.timeout(_WORKER_STARTUP_S):
                    assert proc.stdout is not None
                    ready_raw = await proc.stdout.readexactly(_U32.size)
                    (code,) = _U32.unpack(ready_raw)
                    if code != 0:
                        raise RuntimeError("Cleanup helper reported startup error.")
                    # Warm-up runs on the private local proc BEFORE publishing self._worker,
                    # so it can never share the pipe with a live dictation request.
                    await _predict_coreml_proc(proc, warm_ids)
            except BaseException:
                await _terminate_proc(proc, force=True)
                raise
        else:
            from cleanup_v3_onnx import OnnxCleanupModel

            def _load_and_warm_onnx():
                model = OnnxCleanupModel(
                    folder / "cleanup_tagger_v3.int8.onnx",
                    expected_folds=config.expected_folded_matmuls,
                )
                model.run_heads(warm_ids)
                return model

            onnx_model = await self._run_onnx_in_slot(_load_and_warm_onnx)

        # Publish the warmed worker atomically under self._lock unless disabled while loading.
        discard_proc: asyncio.subprocess.Process | None = None
        async with self._lock:
            if not self._enabled or start_enabled_gen != self._enabled_gen:
                discard_proc = proc
            else:
                discard_proc = self._worker if self._worker is not proc else None
                self._worker = proc
                self._onnx_model = onnx_model
                self._active_backend = backend
                self._config = config
                self._tokenizer = tokenizer
                self._worker_gen += 1
                self._schedule_idle()
        if discard_proc is not None:
            await _terminate_proc(discard_proc)

    async def _stop_worker(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        proc, self._worker = self._worker, None
        self._onnx_model = None
        self._active_backend = None
        self._config = None
        self._tokenizer = None
        if proc is not None:
            await _terminate_proc(proc)

    async def release(self) -> None:
        self._enabled = False
        self._enabled_gen += 1
        self._load_error = None
        if self._warming is not None and not self._warming.done():
            self._warming.cancel()
            with suppress(asyncio.CancelledError):
                await self._warming
        async with self._lock:
            await self._stop_worker()
        if self._reapers:
            await asyncio.gather(*list(self._reapers), return_exceptions=True)

    async def close(self) -> None:
        self._enabled = False
        self._enabled_gen += 1
        if self._downloading is not None and not self._downloading.done():
            self._downloading.cancel()
            with suppress(asyncio.CancelledError):
                await self._downloading
        await self.release()
        if self._onnx_inflight is not None and not self._onnx_inflight.done():
            with suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(self._onnx_inflight), timeout=2.0)

    async def _predict_window(self, input_ids: list[int]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        if self._active_backend == "onnx" and self._onnx_model is not None:
            return await self._run_onnx_in_slot(self._onnx_model.run_heads, input_ids)
        proc = self._worker
        if proc is None:
            raise RuntimeError("Cleanup worker is not running.")
        return await _predict_coreml_proc(proc, input_ids)

    async def _score_line(
        self, words: list[str], asr: str, casual: bool, *, deadline: float | None = None,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        assert self._tokenizer is not None
        n = len(words)
        action = np.zeros((n, 15), dtype=np.float32)
        left = np.zeros((n, 64), dtype=np.float32)
        right = np.zeros((n, 64), dtype=np.float32)
        case = np.zeros((n, 4), dtype=np.float32)
        span = np.zeros((n, 11), dtype=np.float32)
        margins = [0] * n
        max_len = 512 if self._active_backend == "coreml" else 256
        for start_idx, input_ids, first_pos in self._tokenizer.windows(words, asr, casual, max_len=max_len):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError
            a_out, l_out, r_out, c_out, s_out = await self._predict_window(input_ids)
            w_len = len(first_pos)
            for local, tok_at in enumerate(first_pos):
                atom_i = start_idx + local
                margin = min(local, w_len - 1 - local) + 1
                if margin > margins[atom_i]:
                    action[atom_i] = a_out[tok_at]
                    left[atom_i] = l_out[tok_at]
                    right[atom_i] = r_out[tok_at]
                    case[atom_i] = c_out[tok_at]
                    span[atom_i] = s_out[tok_at]
                    margins[atom_i] = margin
        if 0 in margins:
            raise RuntimeError("cleanup v3 missing atom scores")
        return action, left, right, case, span

    def _budget_seconds(self, text: str, warm: bool) -> float:
        if not warm:
            return _LOADING_BUDGET_S
        windows = sum(
            max(1, (len(line.split()) + _WORDS_PER_WINDOW - 1) // _WORDS_PER_WINDOW)
            for line in text.split("\n")
            if line.strip()
        )
        return min(_LOADING_BUDGET_S, _WARM_BUDGET_S + _PER_WINDOW_BUDGET_S * max(0, windows - 1))

    async def clean(
        self,
        text: str,
        *,
        languages: tuple[str, ...] | list[str] = (),
        vocabulary: tuple[str, ...] | list[str] = (),
        asr: str = "qwen3",
        casual: bool = False,
        is_numbers_only: bool = False,
    ) -> CleanupResult:
        if not text.strip() or is_numbers_only:
            return CleanupResult(text=text, applied=False, latency_ms=0)
        if not english_only_language(languages):
            if is_detect_language(languages):
                return CleanupResult(text=text, applied=False, latency_ms=0, fallback=DETECT_SKIP_REASON)
            return CleanupResult(text=text, applied=False, latency_ms=0)

        if not self._enabled:
            return CleanupResult(text=text, applied=False, latency_ms=0)

        started = time.perf_counter()
        st = self.status()
        if st == "unavailable":
            return CleanupResult(text=text, applied=False, latency_ms=0, fallback="cleanup is unavailable on this platform")
        if st != "ready":
            if st == "notInstalled":
                self.prepare()
            reason = "the cleanup model is still downloading" if self.status() == "downloading" else "the cleanup model is not installed"
            return CleanupResult(text=text, applied=False, latency_ms=0, fallback=reason)

        warm = self._is_loaded()
        budget = self._budget_seconds(text, warm)
        deadline = time.monotonic() + budget

        if not warm:
            if self._load_error is not None and (time.monotonic() - self._load_error[0]) < _LOAD_RETRY_COOLDOWN_S:
                return CleanupResult(text=text, applied=False, latency_ms=0, fallback=self._load_error[1])
            warming_task = self._ensure_warming_task()
            if warming_task is not None:
                try:
                    rem = max(0.001, deadline - time.monotonic())
                    # Shield cold loading so a 1s timeout returns raw text immediately
                    # while letting the model finish loading for the next dictation.
                    await asyncio.wait_for(asyncio.shield(warming_task), timeout=rem)
                except TimeoutError:
                    latency_ms = round((time.perf_counter() - started) * 1000)
                    reason = f"the cleanup model was still loading after {round(budget * 1000)} ms"
                    logger.warning("Dictation cleanup timed out (%s); keeping raw transcript.", reason)
                    return CleanupResult(text=text, applied=False, latency_ms=latency_ms, fallback=reason)
            if not self._is_loaded():
                latency_ms = round((time.perf_counter() - started) * 1000)
                reason = self._load_error[1] if self._load_error is not None else "cleanup model failed to load"
                return CleanupResult(text=text, applied=False, latency_ms=latency_ms, fallback=reason)

        rem = deadline - time.monotonic()
        if rem <= 0:
            latency_ms = round((time.perf_counter() - started) * 1000)
            reason = (
                f"the cleanup took longer than {round(budget * 1000)} ms"
                if warm else f"the cleanup model was still loading after {round(budget * 1000)} ms"
            )
            return CleanupResult(text=text, applied=False, latency_ms=latency_ms, fallback=reason)

        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=rem)
        except TimeoutError:
            latency_ms = round((time.perf_counter() - started) * 1000)
            reason = f"the cleanup took longer than {round(budget * 1000)} ms"
            logger.warning("Dictation cleanup timed out waiting for worker (%s); keeping raw transcript.", reason)
            return CleanupResult(text=text, applied=False, latency_ms=latency_ms, fallback=reason)

        try:
            if not self._enabled:
                return CleanupResult(text=text, applied=False, latency_ms=0)
            if not self._is_loaded():
                latency_ms = round((time.perf_counter() - started) * 1000)
                return CleanupResult(text=text, applied=False, latency_ms=latency_ms, fallback="cleanup worker is not ready")
            assert self._config is not None
            protected = build_protected_terms(vocabulary)
            vocab_tuple = tuple(vocabulary)
            raw_lines = text.split("\n")
            fenced_lines = fenced_line_mask(raw_lines)
            out_lines: list[str] = []
            try:
                inner_rem = max(0.001, deadline - time.monotonic())
                async with asyncio.timeout(inner_rem):
                    # Keep the ONNX inference slot occupied until any timed-out background call exits.
                    if self._active_backend == "onnx" and self._onnx_inflight is not None and not self._onnx_inflight.done():
                        await asyncio.shield(self._onnx_inflight)
                    for line, is_fenced in zip(raw_lines, fenced_lines):
                        if is_fenced or not line.strip():
                            out_lines.append(line)
                            continue
                        atoms = atomize(line)
                        words = atoms.model_words()
                        a_out, l_out, r_out, c_out, s_out = await self._score_line(
                            words, asr, casual, deadline=deadline,
                        )
                        rendered = decode_and_render_line(
                            line, a_out, l_out, r_out, c_out, s_out, self._config,
                            asr=asr, protected_terms=protected, vocabulary=vocab_tuple,
                        )
                        out_lines.append(rendered)
            except TimeoutError:
                # Synchronously detach & kill any Core ML worker BEFORE releasing self._lock
                # so the next dictation can never read an incomplete/stale pipe response.
                if self._active_backend == "coreml":
                    self._detach_and_kill_worker_sync()
                latency_ms = round((time.perf_counter() - started) * 1000)
                reason = (
                    f"the cleanup took longer than {round(budget * 1000)} ms"
                    if warm else f"the cleanup model was still loading after {round(budget * 1000)} ms"
                )
                logger.warning("Dictation cleanup timed out (%s); keeping raw transcript.", reason)
                return CleanupResult(text=text, applied=False, latency_ms=latency_ms, fallback=reason)
            except BaseException as exc:
                if self._active_backend == "coreml":
                    self._detach_and_kill_worker_sync()
                if isinstance(exc, asyncio.CancelledError):
                    raise
                latency_ms = round((time.perf_counter() - started) * 1000)
                logger.warning("Dictation cleanup failed (%s); keeping raw transcript.", exc)
                return CleanupResult(text=text, applied=False, latency_ms=latency_ms, fallback=str(exc) or "cleanup failed")

            cleaned = finish_cleaned_text("\n".join(out_lines), vocab_tuple)
            self._schedule_idle()
            latency_ms = round((time.perf_counter() - started) * 1000)
            return CleanupResult(
                text=cleaned, applied=True, latency_ms=latency_ms, changed=(cleaned != text),
            )
        finally:
            self._lock.release()
