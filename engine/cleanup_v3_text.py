"""Deterministic ITN, clock formatting, email/dev post-passes, and English casing for CleanupTaggerV3."""

from __future__ import annotations

import re
from unicodedata import normalize

# --- Atom normalization helpers ---

_CLOSERS_STRIP = "\"'”’)]}"
_OPENERS_STRIP = "([{\"'“‘"
_EDGE_PUNCT = ",.?!;:\"'”’)]}"

def norm_word(word: str) -> str:
    """Lowercase word stripped of leading/trailing punctuation."""
    start = 0
    end = len(word)
    while start < end and not word[start].isalnum():
        start += 1
    while end > start and not word[end - 1].isalnum():
        end -= 1
    return word[start:end].lower()


def is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x323AF
        or 0x3000 <= code <= 0x303F
        or 0xFF01 <= code <= 0xFF60
        or 0xFFE0 <= code <= 0xFFEE
    )


# --- Closed-grammar ITN (port of hex-dev/src/dictation/cleanup/v2/itn.rs) ---

_ONES: dict[str, int] = {
    "zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS: dict[str, int] = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_SCALES: dict[str, int] = {
    "thousand": 1_000, "million": 1_000_000, "billion": 1_000_000_000,
}
_ORDINALS: dict[str, tuple[int, str]] = {
    "first": (1, "st"), "second": (2, "nd"), "third": (3, "rd"), "fourth": (4, "th"),
    "fifth": (5, "th"), "sixth": (6, "th"), "seventh": (7, "th"), "eighth": (8, "th"),
    "ninth": (9, "th"), "tenth": (10, "th"), "eleventh": (11, "th"), "twelfth": (12, "th"),
    "thirteenth": (13, "th"), "fourteenth": (14, "th"), "fifteenth": (15, "th"),
    "sixteenth": (16, "th"), "seventeenth": (17, "th"), "eighteenth": (18, "th"),
    "nineteenth": (19, "th"), "twentieth": (20, "th"), "thirtieth": (30, "th"),
    "fortieth": (40, "th"), "fiftieth": (50, "th"), "sixtieth": (60, "th"),
    "seventieth": (70, "th"), "eightieth": (80, "th"), "ninetieth": (90, "th"),
}
_CURRENCIES: dict[str, str] = {
    "dollar": "$", "dollars": "$", "buck": "$", "bucks": "$",
    "euro": "€", "euros": "€", "pound": "£", "pounds": "£",
}
_UNITS: dict[str, str] = {
    "millisecond": "millisecond", "milliseconds": "milliseconds", "ms": "ms",
    "second": "second", "seconds": "seconds", "sec": "s", "secs": "s",
    "minute": "minute", "minutes": "minutes", "min": "min", "mins": "min",
    "hour": "hour", "hours": "hours", "hr": "hr", "hrs": "hrs",
    "kilogram": "kg", "kilograms": "kg", "kilo": "kg", "kilos": "kg",
    "gram": "g", "grams": "g", "milligram": "milligram", "milligrams": "milligrams",
    "pound": "lb", "pounds": "lb", "ounce": "oz", "ounces": "oz",
    "kilometer": "km", "kilometers": "km", "kilometre": "km", "kilometres": "km",
    "meter": "m", "meters": "m", "metre": "m", "metres": "m",
    "centimeter": "cm", "centimeters": "cm", "millimeter": "mm", "millimeters": "mm",
    "mile": "mi", "miles": "mi", "foot": "ft", "feet": "ft", "inch": "in", "inches": "in",
    "byte": "B", "bytes": "B", "kilobyte": "KB", "kilobytes": "KB",
    "megabyte": "MB", "megabytes": "MB", "meg": "MB", "megs": "MB",
    "gigabyte": "GB", "gigabytes": "GB", "gig": "GB", "gigs": "GB",
    "terabyte": "TB", "terabytes": "TB", "hertz": "Hz", "kilohertz": "kHz",
    "megahertz": "MHz", "gigahertz": "GHz", "watt": "W", "watts": "W",
    "kilowatt": "kW", "kilowatts": "kW", "volt": "V", "volts": "V",
    "amp": "A", "amps": "A", "pixel": "px", "pixels": "px", "mph": "mph",
}
_SYMBOLS: dict[str, str] = {
    "at": "@", "dot": ".", "period": ".", "point": ".",
    "slash": "/", "backslash": "\\", "colon": ":",
    "dash": "-", "hyphen": "-", "minus": "-", "underscore": "_", "plus": "+",
}
_EMAIL_TLDS = frozenset({
    "com", "org", "net", "io", "dev", "ai", "co", "app", "edu", "gov", "ly", "gg", "xyz",
    "me", "uk", "ca", "de", "fr", "jp", "us", "au", "eu", "nl", "ch", "se", "nz", "in",
    "br", "es", "it", "info", "biz",
})
_MERIDIEMS = {"am": "AM", "pm": "PM", "a.m": "AM", "p.m": "PM", "a.m.": "AM", "p.m.": "PM"}


def is_amount_word(word: str) -> bool:
    return word in _UNITS or word in _CURRENCIES


def _parse_int(words: list[str]) -> int | None:
    if not words:
        return None
    if len(words) == 1 and words[0].isdigit():
        return int(words[0])
    total = 0
    current = 0
    seen = False
    for token in words:
        if token == "and":
            continue
        if token in _ONES:
            current += _ONES[token]
            seen = True
        elif token in _TENS:
            current += _TENS[token]
            seen = True
        elif token == "hundred":
            current = (current or 1) * 100
            seen = True
        elif token in _SCALES:
            total += (current or 1) * _SCALES[token]
            current = 0
            seen = True
        else:
            return None
    return (total + current) if seen else None


def _parse_decimal(words: list[str]) -> str | None:
    if "point" not in words:
        return None
    idx = words.index("point")
    left = _parse_int(words[:idx])
    right = words[idx + 1:]
    if left is None or not right:
        return None
    digits = []
    for tok in right:
        if tok.isdigit():
            digits.append(tok)
        elif tok in _ONES and _ONES[tok] < 10:
            digits.append(str(_ONES[tok]))
        else:
            return None
    return f"{left}.{''.join(digits)}"


def _parse_number(words: list[str]) -> str | None:
    if not words:
        return None
    # "forty two dollars and fifty cents" -> "$42.50"
    if len(words) >= 4 and words[-1] in ("cent", "cents"):
        cur_idx = next((i for i, w in enumerate(words) if w in _CURRENCIES), None)
        if cur_idx is not None and cur_idx > 0:
            sym = _CURRENCIES[words[cur_idx]]
            cent_words = words[cur_idx + 1:-1]
            if cent_words and cent_words[0] == "and":
                cent_words = cent_words[1:]
            whole = _parse_int(words[:cur_idx])
            cents = _parse_int(cent_words)
            if whole is not None and cents is not None and 0 <= cents < 100:
                whole_str = f"{whole:,}" if whole >= 1000 else str(whole)
                return f"{sym}{whole_str}.{cents:02d}"
    # Percent
    if len(words) >= 2 and words[-1] in ("percent", "percentage"):
        val = _parse_decimal(words[:-1])
        if val is None:
            iv = _parse_int(words[:-1])
            val = str(iv) if iv is not None else None
        return f"{val}%" if val is not None else None
    # Currency ("fifty dollars")
    if len(words) >= 2 and words[-1] in _CURRENCIES:
        sym = _CURRENCIES[words[-1]]
        val = _parse_decimal(words[:-1])
        if val is None:
            iv = _parse_int(words[:-1])
            val = str(iv) if iv is not None else None
        return f"{sym}{val}" if val is not None else None
    # Spoken time ("two thirty", "two thirty pm", "fourteen thirty")
    meridiem = ""
    core = words
    if len(core) >= 2 and core[-1] in _MERIDIEMS:
        meridiem = " " + _MERIDIEMS[core[-1]]
        core = core[:-1]
    elif len(core) >= 3 and core[-2:] in (["a", "m"], ["p", "m"]):
        meridiem = " AM" if core[-2] == "a" else " PM"
        core = core[:-2]
    if meridiem and len(core) == 1:
        hour = _parse_int(core)
        if hour is not None and 1 <= hour <= 12:
            return f"{hour}{meridiem}"
    if len(core) >= 2:
        hour = _parse_int(core[:1])
        minute = _parse_int(core[1:])
        max_h = 12 if meridiem else 23
        if hour is not None and minute is not None and 0 <= hour <= max_h and 0 <= minute <= 59:
            if not (hour == 0 and meridiem) and (meridiem or minute >= 10 or core[1] == "oh"):
                return f"{hour}:{minute:02d}{meridiem}"
    # Ordinal ("twenty first" -> "21st")
    if words[-1] in _ORDINALS:
        val, suf = _ORDINALS[words[-1]]
        if len(words) == 1:
            return f"{val}{suf}"
        prefix = _parse_int(words[:-1])
        if prefix is not None and prefix % 10 == 0 and val < 10:
            return f"{prefix + val}{suf}"
    # "twenty five k" / "five grand" -> "25k" / "5k"
    if len(words) >= 2 and words[-1] in ("k", "grand"):
        iv = _parse_int(words[:-1])
        if iv is not None:
            return f"{iv}k"
    # Decimal
    dec = _parse_decimal(words)
    if dec is not None:
        return dec
    # Plain integer (avoid turning single small prose "one" into "1")
    if len(words) == 1 and words[0] in ("one", "oh"):
        return None
    iv = _parse_int(words)
    return str(iv) if iv is not None else None


def _format_unit(words: list[str]) -> str | None:
    if len(words) < 2:
        return None
    if len(words) >= 3 and words[-2] in ("degree", "degrees") and words[-1] in ("fahrenheit", "celsius"):
        num = _parse_decimal(words[:-2])
        if num is None:
            iv = _parse_int(words[:-2])
            num = str(iv) if iv is not None else None
        if num is not None:
            scale = "°F" if words[-1] == "fahrenheit" else "°C"
            return f"{num} {scale}"
    if words[-1] not in _UNITS:
        return None
    unit = _UNITS[words[-1]]
    num = _parse_decimal(words[:-1])
    whole = None
    if num is None:
        whole = _parse_int(words[:-1])
        num = str(whole) if whole is not None else None
    if num is None:
        return None
    # "twenty second" is the 22nd, not "20 second".
    if words[-1] in ("second", "minute", "hour", "milligram") and whole is not None and whole != 1:
        return None
    return f"{num} {unit}"


def _format_email(words: list[str]) -> str | None:
    if "at" not in words:
        return None
    idx = words.index("at")
    local_parts = words[:idx]
    domain_parts = words[idx + 1:]
    if not local_parts or not domain_parts:
        return None

    def join_parts(parts: list[str]) -> str | None:
        out: list[str] = []
        for tok in parts:
            if tok in ("dot", "period", "point"):
                out.append(".")
            elif tok in ("dash", "hyphen", "minus"):
                out.append("-")
            elif tok == "underscore":
                out.append("_")
            elif tok == "plus":
                out.append("+")
            elif re.fullmatch(r"[a-z0-9._+-]+", tok):
                out.append(tok)
            else:
                return None
        joined = "".join(out)
        if not joined or joined.startswith(".") or joined.endswith(".") or ".." in joined:
            return None
        return joined

    local = join_parts(local_parts)
    domain = join_parts(domain_parts)
    if not local or not domain or "." not in domain:
        return None
    tld = domain.rsplit(".", 1)[-1]
    if tld not in _EMAIL_TLDS:
        return None
    return f"{local}@{domain}"


def _format_url(words: list[str]) -> str | None:
    if len(words) < 2:
        return None
    if not any(tok in ("dot", "slash", "colon") or "." in tok for tok in words):
        return None
    out: list[str] = []
    i = 0
    while i < len(words):
        tok = words[i]
        if tok in ("http", "https") and i + 1 < len(words) and words[i + 1] == "colon":
            out.append(f"{tok}:")
            i += 2
            continue
        if tok in _SYMBOLS:
            out.append(_SYMBOLS[tok])
        elif re.fullmatch(r"[a-z0-9._~:/?#\[\]@!$&'()*+,;=-]+", tok):
            out.append(tok)
        else:
            return None
        i += 1
    joined = "".join(out)
    if "." not in joined or joined.startswith(".") or joined.endswith("."):
        return None
    return joined


_CODE_SYMBOLS: dict[str, str] = {
    "dot": ".", "slash": "/", "backslash": "\\", "colon": ":",
    "dash": "-", "hyphen": "-", "minus": "-", "underscore": "_",
    "plus": "+", "hash": "#", "equals": "=", "ampersand": "&", "tilde": "~",
}
_CODE_MARK = re.compile(r"[/_\\:@#=~&+-]|\.[a-z0-9]")
_CODE_IDENT = re.compile(r"^[a-z][a-z0-9]*$")
_SYMBOL_META_NOUNS = frozenset({
    "badge", "badges", "button", "buttons", "char", "character", "characters", "chars",
    "command", "commands", "delimiter", "delimiters", "glyph", "glyphs", "icon", "icons",
    "key", "keys", "literal", "literals", "mark", "marks", "menu", "menus", "operator",
    "operators", "pill", "pills", "prefix", "prefixes", "prompt", "prompts", "separator",
    "separators", "shortcut", "shortcuts", "sign", "signs", "stroke", "strokes", "suffix",
    "suffixes", "symbol", "symbols", "syntax", "token", "tokens",
})
_SLASH_PROSE_MODIFIERS = frozenset({
    "a", "an", "bare", "broken", "double", "duplicate", "extra", "leading", "literal",
    "missing", "my", "our", "random", "single", "stray", "that", "the", "these", "this",
    "those", "trailing", "unexpected", "weird", "your",
})
_PROSE_CAMEL_BLOCKLIST = frozenset({
    "a", "already", "also", "although", "am", "an", "and", "are", "at", "be", "because", "been",
    "being", "but", "can", "could", "did", "do", "does", "even", "had", "have", "he", "her", "him",
    "his", "how", "i", "its", "just", "may", "me", "might", "must", "my", "no", "nor", "not",
    "only", "or", "our", "really", "shall", "she", "should", "so", "still", "that", "the", "their",
    "them", "these", "they", "this", "those", "though", "unless", "until", "us", "very", "was",
    "we", "were", "what", "when", "where", "whether", "which", "while", "who", "whom", "whose",
    "why", "will", "would", "yet", "you", "your",
})
_EXPLICIT_CAMEL_HEAD_BLOCKLIST = frozenset({
    "a", "an", "and", "are", "because", "but", "could", "for", "if", "in", "of", "or", "should",
    "that", "the", "this", "versus", "vs", "was", "were", "when", "where", "which", "while",
    "will", "with", "without", "would",
})
_REACT_HOOK_STEMS = frozenset({
    "atom", "auth", "callback", "context", "debug", "deferred", "dispatch", "effect", "field",
    "focus", "form", "history", "hover", "id", "imperative", "knobs", "locale", "location",
    "memo", "motion", "mutation", "navigate", "optimistic", "params", "portal", "query",
    "reducer", "ref", "route", "router", "selector", "signal", "spring", "state", "store",
    "theme", "transition",
})


def _parse_code_pieces(words: list[str]) -> list[tuple[bool, str]]:
    has_slash = "slash" in words
    pieces: list[tuple[bool, str]] = []
    i = 0
    while i < len(words):
        w = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else None
        if w == "forward" and nxt == "slash":
            pieces.append((True, "/"))
            i += 2
            continue
        if w == "colon" and nxt == "colon":
            pieces.append((True, "::"))
            i += 2
            continue
        if i == 0 and w == "at" and has_slash:
            pieces.append((True, "@"))
            i += 1
            continue
        if w in _CODE_SYMBOLS:
            pieces.append((True, _CODE_SYMBOLS[w]))
        else:
            pieces.append((False, w))
        i += 1
    return pieces


def _format_code(raw_words: list[str], words: list[str]) -> str | None:
    pieces = _parse_code_pieces(words)
    sym_count = sum(1 for is_sym, _ in pieces if is_sym)
    if sym_count > 0:
        if len(pieces) < 2:
            return None
        for (sa, wa), (sb, wb) in zip(pieces, pieces[1:]):
            if not sa and not sb:
                if not (len(wa) == 1 and (len(wb) == 1 or (wb.isascii() and wb.isdigit()))):
                    return None
        embedded_code = any((not is_sym) and _CODE_MARK.search(val) for is_sym, val in pieces)
        if sym_count == 1 and not embedded_code:
            if pieces[-1][0]:
                return None
            if len(pieces) == 2 and pieces[0][0] and (not pieces[1][0]) and pieces[1][1] in _SYMBOL_META_NOUNS:
                return None
            if len(pieces) == 3 and (not pieces[0][0]) and pieces[1][0] and (not pieces[2][0]):
                left, sym, right = pieces[0][1], pieces[1][1], pieces[2][1]
                if sym not in ("_", "::"):
                    if right in _SYMBOL_META_NOUNS:
                        return None
                    if sym == "/" and left in _SLASH_PROSE_MODIFIERS:
                        return None
        joined = "".join(val for _, val in pieces)
        return joined if _CODE_MARK.search(joined) else None

    pairs = list(zip(raw_words, words))
    has_style_tail = lambda ps: any(
        b[1] == "case" and a[1] in ("camel", "snake", "kebab", "pascal", "title", "upper", "lower")
        for a, b in zip(ps, ps[1:])
    )
    has_internal_upper = lambda raw: any(
        a.islower() and b.isupper()
        for a, b in zip(raw.strip("\"'()[]{}“”‘’`").rstrip(",.?!;:"), raw.strip("\"'()[]{}“”‘’`").rstrip(",.?!;:")[1:])
    )

    def lower_camel(ps: list[tuple[str, str]]) -> str:
        out: list[str] = []
        for idx, (raw, lower) in enumerate(ps):
            if has_internal_upper(raw):
                core = raw.strip("\"'()[]{}“”‘’`").rstrip(",.?!;:")
                if core:
                    out.append((core[0].lower() if idx == 0 else core[0].upper()) + core[1:])
                    continue
            out.append(lower if idx == 0 else (lower[0].upper() + lower[1:]))
        return "".join(out)

    explicit: list[tuple[str, str]] | None = None
    if len(pairs) >= 3 and pairs[0][1] == "lower" and pairs[1][1] == "camel" and pairs[2][1] == "case":
        explicit = pairs[3:]
    elif len(pairs) >= 2 and pairs[0][1] == "camel" and pairs[1][1] == "case":
        explicit = pairs[2:]
    elif len(pairs) >= 1 and pairs[0][1] == "camelcase":
        explicit = pairs[1:]
    if explicit is not None:
        if (
            2 <= len(explicit) <= 6
            and all(_CODE_IDENT.match(w) for _, w in explicit)
            and not has_style_tail(explicit)
            and explicit[0][1] not in _EXPLICIT_CAMEL_HEAD_BLOCKLIST
        ):
            return lower_camel(explicit)
        return None

    if not (2 <= len(pairs) <= 6) or not all(_CODE_IDENT.match(w) for _, w in pairs):
        return None
    if has_style_tail(pairs) or any(w in _PROSE_CAMEL_BLOCKLIST for _, w in pairs):
        return None
    if len({w for _, w in pairs}) != len(pairs):
        return None
    if any(has_internal_upper(raw) for raw, _ in pairs):
        return lower_camel(pairs)
    head = pairs[0][1]
    tail = [w for _, w in pairs[1:]]
    if head == "use":
        if any(w in _REACT_HOOK_STEMS for w in tail) or (
            len(pairs) >= 3 and (tail[0], tail[1]) in (("layout", "effect"), ("local", "storage"), ("session", "storage"))
        ):
            return lower_camel(pairs)
    elif head in ("get", "set") and len(pairs) == 2 and tail[0] in ("attribute", "immediate", "interval", "item", "property", "state", "timeout"):
        return lower_camel(pairs)
    elif head in ("get", "find", "fetch", "load", "select", "query", "delete", "remove", "lookup", "filter", "sort", "group") and len(pairs) >= 4:
        if "by" in tail[1:-1]:
            return lower_camel(pairs)
    elif head in ("on", "handle") and len(pairs) == 2 and tail[0] in (
        "blur", "change", "click", "close", "focus", "input", "keydown", "keypress", "keyup",
        "mousedown", "mousemove", "mouseup", "press", "submit",
    ):
        return lower_camel(pairs)
    elif head in ("on", "handle") and len(pairs) == 3 and tail[0] in ("key", "mouse", "pointer", "touch") and tail[1] in (
        "down", "enter", "leave", "move", "press", "up",
    ):
        return lower_camel(pairs)
    return None


def format_itn_span(kind: str, raw_words: list[str]) -> str | None:
    """Format an intact surviving ITN span, preserving outer edge punctuation."""
    if not raw_words or any("`" in w for w in raw_words):
        return None
    first = raw_words[0]
    last = raw_words[-1]
    lead_len = len(first) - len(first.lstrip(_OPENERS_STRIP))
    lead = first[:lead_len]
    trail_stripped = last.rstrip(_EDGE_PUNCT)
    trail = last[len(trail_stripped):]
    cleaned = [norm_word(w) for w in raw_words]
    if any(not w for w in cleaned):
        return None
    if kind == "NUMBER":
        formatted = _parse_number(cleaned)
    elif kind == "UNIT":
        formatted = _format_unit(cleaned)
    elif kind == "EMAIL":
        formatted = _format_email(cleaned)
    elif kind == "URL":
        formatted = _format_url(cleaned)
    elif kind == "CODE":
        formatted = _format_code(raw_words, cleaned)
    else:
        formatted = None
    if formatted is None:
        return None
    return f"{lead}{formatted}{trail}"


# --- Shared Markdown Fence & Inline Code Span Protection ---

_OPEN_FENCE_RE = re.compile(r"^[ \t]*(`{3,})[^`]*$")


def fenced_line_mask(lines: list[str]) -> list[bool]:
    """Identify every line inside a Markdown fenced code block (``` at line start).

    A closing fence must sit at the start of a line with at least as many backticks
    as the opener and only trailing whitespace, so embedded backticks inside a string
    literal (e.g. ``sep = "```"``) never prematurely close the fence.
    """
    n = len(lines)
    mask = [False] * n
    if not any("```" in line for line in lines):
        return mask
    i = 0
    while i < n:
        opener = _OPEN_FENCE_RE.match(lines[i])
        if opener:
            fence_len = len(opener.group(1))
            close_re = re.compile(r"^[ \t]*`{" + str(fence_len) + r",}[ \t]*$")
            close = next((j for j in range(i + 1, n) if close_re.match(lines[j])), None)
            end_idx = close if close is not None else (n - 1)
            for k in range(i, end_idx + 1):
                mask[k] = True
            i = end_idx + 1
            continue
        i += 1
    return mask


def _split_inline_code(line: str) -> list[tuple[bool, str]]:
    """Split a single non-fenced line into alternating (is_code, segment) chunks for inline backtick spans."""
    if "`" not in line:
        return [(False, line)]
    segments: list[tuple[bool, str]] = []
    n = len(line)
    i = 0
    plain_start = 0
    while i < n:
        if line[i] == "`":
            tick_end = i
            while tick_end < n and line[tick_end] == "`":
                tick_end += 1
            tick_len = tick_end - i
            delim = "`" * tick_len
            # Find an exact matching backtick run on the same line.
            search = tick_end
            close = -1
            while search < n:
                pos = line.find(delim, search)
                if pos == -1:
                    break
                after = pos + tick_len
                if (pos == 0 or line[pos - 1] != "`") and (after == n or line[after] != "`"):
                    close = after
                    break
                search = pos + 1
            if close != -1:
                if plain_start < i:
                    segments.append((False, line[plain_start:i]))
                segments.append((True, line[i:close]))
                i = close
                plain_start = i
                continue
            i = tick_end
            continue
        i += 1
    if plain_start < n:
        segments.append((False, line[plain_start:]))
    return segments


def split_code_segments(text: str) -> list[tuple[bool, str]]:
    """Split text into alternating (is_code, segment) chunks using line-position fences and inline code spans."""
    if "`" not in text:
        return [(False, text)]
    raw_lines = text.split("\n")
    fenced = fenced_line_mask(raw_lines)
    segments: list[tuple[bool, str]] = []
    for idx, (line, is_fenced) in enumerate(zip(raw_lines, fenced)):
        suffix = "\n" if idx + 1 < len(raw_lines) else ""
        if is_fenced:
            if segments and segments[-1][0]:
                segments[-1] = (True, segments[-1][1] + line + suffix)
            else:
                segments.append((True, line + suffix))
        else:
            for is_code, part in _split_inline_code(line):
                if segments and segments[-1][0] == is_code:
                    segments[-1] = (is_code, segments[-1][1] + part)
                else:
                    segments.append((is_code, part))
            if suffix:
                if segments and not segments[-1][0]:
                    segments[-1] = (False, segments[-1][1] + suffix)
                else:
                    segments.append((False, suffix))
    return segments


def _outside_code(text: str, fn) -> str:
    if "`" not in text:
        return fn(text)
    return "".join(seg if is_code else fn(seg) for is_code, seg in split_code_segments(text))


# --- Clock time post-pass (port of hex-dev/src/dictation/cleanup/v2/clock.rs) ---

_CLOCK_DOT = re.compile(r'^([("\'\[]*)(\d{1,2})\.([0-5]\d)(am|pm)?([,.?!;:)"\'\]]*)$', re.I)
_CLOCK_LEADS = frozenset({
    "at", "by", "around", "until", "till", "til", "before", "after", "from", "between",
})
_NON_TIME_LEADS = frozenset({"in", "since", "year", "port", "rfc", "iso", "over", "under"})
_CLOCK_MERIDIEMS = frozenset({"am", "pm", "a.m", "p.m", "a.m.", "p.m."})
_TIME_ANCHORS = frozenset({"utc", "gmt", "est", "pst", "cet"})
_LOCAL_TIME_FOLLOWERS = frozenset({
    "time", "and", "or", "to", "until", "through", "on", "in", "at", "for", "with", "then",
    "so", "but", "if", "when", "please",
})
_LOCAL_END_PUNCT = (",", ".", "?", "!", ";", ":", ")", "]", "}", '"', "'", "”", "’")
_CLOCK_EVENT_WORDS = frozenset({
    "alarm", "appointment", "arrive", "arrives", "arrival", "boarding", "breakfast",
    "brunch", "call", "checkin", "coffee", "depart", "departs", "departure", "dinner",
    "flight", "interview", "landing", "lunch", "meet", "meeting", "schedule",
    "scheduled", "standup", "sync", "train", "wake",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
})
_CLAUSE_BREAK_WORDS = frozenset({"and", "but", "or", "then", "because", "while", "where", "whereas", "though", "although"})
_AMOUNT_LEADS = frozenset({
    "priced", "trading", "trades", "traded", "valued", "sold", "selling", "costs", "cost",
    "rated", "capped", "pegged", "peaked", "pinned", "locked", "measured", "clocked",
    "benchmarked", "stayed", "set", "stand", "stands", "stood", "stable", "fixed",
    "steady", "flat", "constant", "level", "holding", "held", "kept", "unit", "version",
    "zoom", "ph", "ratio", "score", "rate", "count", "index", "id", "code", "number",
})
_AMOUNT_FOLLOWERS = frozenset({
    "percent", "percentage", "per", "times", "x", "a", "an", "each", "apiece", "points",
    "point", "gb", "mb", "kb", "tb", "ms", "ns", "us", "ghz", "mhz", "khz", "hz", "fps",
    "db", "px", "rem", "em", "people", "words", "lines", "items", "requests", "records",
    "users", "files", "rows", "columns", "ports", "years", "dollars",
    "vote", "votes", "unit", "units", "copies", "shares", "seats", "degrees", "steps",
    "tries", "attempts", "frames", "samples", "tokens", "pages", "tickets", "orders",
    "members", "guests",
})


def _ends_clock_sentence(word: str) -> bool:
    return word.rstrip("\"'()[]{}”’").endswith((".", "?", "!"))


def _ends_clause(word: str) -> bool:
    return word.rstrip("\"'()[]{}”’").endswith((",", ";", ":", "—", "–", ".", "?", "!"))


def _is_amount_token(word: str) -> bool:
    w = norm_word(word)
    return is_amount_word(w) or w in _AMOUNT_FOLLOWERS


def _has_time_anchor(nxt: str, following: str, *, allow_bare_local: bool = False) -> bool:
    n = norm_word(nxt)
    if n in _TIME_ANCHORS or n in _CLOCK_MERIDIEMS or n == "o'clock":
        return True
    if n in ("your", "my", "our") and norm_word(following) == "time":
        return True
    if n == "hours":
        # "1830 hours" is military time, not "1830 hours of work" / "1830 hours per year".
        f = norm_word(following)
        return not f or nxt.endswith(_LOCAL_END_PUNCT) or f not in ("of", "per", "a", "an", "each", "total")
    if n == "local":
        # "local" modifies a time only in "local time", at a clause/sentence end with time
        # context ("at 1830 local.", "9 to 17, 30 local"), never as an adjective before a noun
        # like "1830 local businesses".
        f = norm_word(following)
        if f == "time":
            return True
        if allow_bare_local and (not f or nxt.endswith(_LOCAL_END_PUNCT) or f in _LOCAL_TIME_FOLLOWERS):
            return True
    return False


def _has_time_context(before: str, lead: str, nxt: str, following: str, *, is_range: bool = False) -> bool:
    ln = norm_word(lead)
    bn = norm_word(before)
    allow_local = is_range or (ln in _CLOCK_LEADS)
    return (
        ln not in _NON_TIME_LEADS
        and bn not in _NON_TIME_LEADS
        and bn not in _AMOUNT_LEADS
        and not _is_amount_token(nxt)
        and (ln in _CLOCK_LEADS or _has_time_anchor(nxt, following, allow_bare_local=allow_local))
    )


def _clause_has_clock_event(raw: list[str], sent_id: list[int], at: int) -> bool:
    """True only when an unambiguous clock-scheduled event directly governs the phrase before `at`."""
    # Require a time lead immediately before `at` (e.g. "meet at 1830", "meet on Thursday at 2.30", "call me at 10.15").
    if at < 2 or sent_id[at - 1] != sent_id[at]:
        return False
    # Scan up to 4 tokens immediately before the lead word within the same clause.
    lo = max(0, at - 5)
    for k in range(at - 2, lo - 1, -1):
        if sent_id[k] != sent_id[at] or _ends_clause(raw[k]):
            break
        w = norm_word(raw[k])
        if w in _CLAUSE_BREAK_WORDS or w in _AMOUNT_LEADS or w in _NON_TIME_LEADS:
            break
        if w in _CLOCK_EVENT_WORDS:
            return True
    return False


def _format_military_time(word: str, *, anchored: bool, clause_has_event: bool) -> str | None:
    core = word.rstrip(",.?!;:")
    if len(core) != 4 or not (core.isascii() and core.isdigit()):
        return None
    hour = int(core[:2])
    minute = int(core[2:])
    if not (hour <= 23 and minute <= 59):
        return None
    if anchored:
        return f"{core[:2]}:{core[2:]}{word[len(core):]}"
    if hour in (19, 20):
        return None
    if clause_has_event:
        return f"{core[:2]}:{core[2:]}{word[len(core):]}"
    return None


def _format_dotted_clock(
    before_lead: str, lead: str, word: str, nxt: str, following: str, *, clause_has_event: bool,
) -> str | None:
    m = _CLOCK_DOT.match(word)
    if not m:
        return None
    hour = int(m.group(2))
    if not (1 <= hour <= 23):
        return None
    meridiem = m.group(4) or ""
    trail = m.group(5) or ""
    follows = norm_word(nxt) if not trail else ""
    if is_amount_word(follows) or follows in _AMOUNT_FOLLOWERS:
        return None
    allow_local = norm_word(lead) in _CLOCK_LEADS
    timed = (
        bool(meridiem)
        or follows in _CLOCK_MERIDIEMS
        or follows == "o'clock"
        or (not trail and _has_time_anchor(nxt, following, allow_bare_local=allow_local))
    )
    if not timed:
        if (
            not clause_has_event
            or norm_word(lead) not in _CLOCK_LEADS
            or norm_word(before_lead) in _AMOUNT_LEADS
        ):
            return None
    return f"{m.group(1)}{m.group(2)}:{m.group(3)}{meridiem}{trail}"


def _format_clock_plain(text: str) -> str:
    if not text or not any(c.isascii() and c.isdigit() for c in text):
        return text
    raw_matches = list(re.finditer(r"\S+", text))
    if not raw_matches:
        return text
    raw = [m.group(0) for m in raw_matches]
    words = list(raw)
    changed = False

    n = len(raw)
    sent_id = [0] * n
    cur_sent = 0
    for idx, m in enumerate(raw_matches):
        if idx > 0:
            prev_gap = text[raw_matches[idx - 1].end():m.start()]
            if "\n" in prev_gap or _ends_clock_sentence(raw[idx - 1]):
                cur_sent += 1
        sent_id[idx] = cur_sent

    for at, word in enumerate(raw):
        same_prev1 = at >= 1 and sent_id[at - 1] == sent_id[at]
        same_prev2 = at >= 2 and sent_id[at - 2] == sent_id[at]
        same_next1 = at + 1 < n and sent_id[at + 1] == sent_id[at]
        same_next2 = at + 2 < n and sent_id[at + 2] == sent_id[at]
        lead = raw[at - 1] if same_prev1 else ""
        before_lead = raw[at - 2] if same_prev2 else ""
        nxt = raw[at + 1] if same_next1 else ""
        following = raw[at + 2] if same_next2 else ""
        has_event = _clause_has_clock_event(raw, sent_id, at)
        allow_local = norm_word(lead) in _CLOCK_LEADS
        written = None
        if _has_time_context(before_lead, lead, nxt, following):
            written = _format_military_time(
                word,
                anchored=_has_time_anchor(nxt, following, allow_bare_local=allow_local),
                clause_has_event=has_event,
            )
        if written is None:
            written = _format_dotted_clock(
                before_lead, lead, word, nxt, following, clause_has_event=has_event,
            )
        if written is not None and written != words[at]:
            words[at] = written
            changed = True

    # Split ranges ("9 to 17, 30 local", "between 0 through 23, 05 utc") require an
    # explicit time anchor in the same sentence so numeric counts stay untouched.
    i = 0
    while i + 3 < n:
        if sent_id[i] != sent_id[i + 3]:
            i += 1
            continue
        t0, t1, t2, t3 = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
        lead = raw[i - 1] if (i >= 1 and sent_id[i - 1] == sent_id[i]) else ""
        before = raw[i - 2] if (i >= 2 and sent_id[i - 2] == sent_id[i]) else ""
        nxt = raw[i + 4] if (i + 4 < n and sent_id[i + 4] == sent_id[i]) else ""
        following = raw[i + 5] if (i + 5 < n and sent_id[i + 5] == sent_id[i]) else ""
        minute = t3.rstrip(",.?!;:")
        h2_str = t2[:-1] if t2.endswith(",") else ""
        if (
            t1.lower() in ("to", "until", "through")
            and t0.isascii() and t0.isdigit() and int(t0) <= 23
            and h2_str.isascii() and h2_str.isdigit() and int(h2_str) <= 23
            and len(minute) == 2 and minute.isascii() and minute.isdigit()
            and int(minute) <= 55 and int(minute) % 5 == 0
            and _has_time_anchor(nxt, following, allow_bare_local=True)
            and _has_time_context(before, lead, nxt, following, is_range=True)
        ):
            words[i] = f"{t0}:00"
            words[i + 2] = f"{h2_str}:{minute}{t3[len(minute):]}"
            words[i + 3] = ""
            changed = True
            i += 4
            continue
        i += 1

    if not changed:
        return text
    out: list[str] = []
    end = 0
    for idx, m in enumerate(raw_matches):
        if words[idx]:
            out.append(text[end:m.start()])
            out.append(words[idx])
        end = m.end()
    out.append(text[end:])
    return "".join(out)


def format_clock_text(text: str) -> str:
    """Format context-anchored clock times ('at 2.30', 'at 1830', and explicitly time-anchored ranges) outside code spans."""
    return _outside_code(text, _format_clock_plain)


# --- Compound vocabulary joining + email normalization + dev tokens (port of post.rs & dev_itn.rs) ---

_MIXED_DOT_EMAIL = re.compile(
    r"([A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z][A-Za-z0-9_-]*)+)[ \t]+[Aa][Tt][ \t]+"
    r"([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:(?:\.|[ \t]+[Dd][Oo][Tt][ \t]+)[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+)"
)
_SPOKEN_DOT = re.compile(r"[ \t]+[Dd][Oo][Tt][ \t]+")
_EMAIL_HANDLE = re.compile(r"\b([A-Za-z]+)\.([A-Za-z]{4,})@([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)")
_LOCAL_BLOCKED_SUFFIXES = frozenset({
    "rs", "ts", "tsx", "js", "jsx", "py", "go", "sh", "zsh", "so", "md", "mdx", "json", "jsonl",
    "ndjson", "toml", "yaml", "yml", "txt", "html", "css", "scss", "sql", "swift", "kt", "java",
    "rb", "php", "cpp", "hpp", "c", "h", "wgsl", "onnx", "gguf", "plist", "xcprivacy", "proto",
    "graphql", "tf", "nix", "lua", "zig", "csv", "xml", "pdf", "png", "jpg", "jpeg", "svg", "gif",
    "mp3", "mp4", "wav", "zip", "tar", "gz", "dmg", "pkg", "app", "exe", "dll", "log", "env",
    "lock", "bak", "tmp", "cfg", "ini", "conf", "com", "org", "net", "io", "dev", "ai", "edu",
    "gov", "xyz", "gg",
})
_DEV_EXTENSIONS = frozenset({
    "c", "cpp", "css", "env", "gguf", "go", "graphql", "h", "hpp", "html", "java", "js", "json",
    "jsonl", "jsx", "kt", "lock", "lua", "md", "mdx", "ndjson", "nix", "onnx", "plist", "proto",
    "py", "rb", "rs", "scss", "sh", "sql", "swift", "tf", "toml", "ts", "tsx", "wgsl", "xcprivacy",
    "yaml", "yml", "zig", "zsh",
})
_PROSE_STEM_STOP = frozenset({
    "a", "all", "also", "am", "an", "and", "any", "are", "as", "at", "be", "been", "big", "black",
    "blue", "both", "but", "by", "can", "connect", "could", "did", "do", "does", "each", "eight",
    "even", "every", "five", "for", "four", "from", "get", "got", "green", "had", "has", "have",
    "he", "her", "here", "him", "his", "how", "if", "in", "into", "is", "it", "its", "just", "let",
    "little", "may", "me", "might", "must", "my", "nine", "no", "nor", "not", "of", "on", "one",
    "only", "onto", "or", "our", "over", "polka", "put", "red", "say", "see", "set", "seven",
    "she", "should", "single", "six", "small", "so", "some", "ten", "than", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "those", "three", "tiny", "to", "too", "two",
    "under", "up", "us", "use", "very", "was", "we", "were", "what", "when", "where", "white",
    "who", "why", "will", "with", "would", "yet", "you", "your",
})
_SHORT_STOPWORDS = frozenset({
    "a", "an", "and", "as", "at", "be", "by", "do", "for", "go", "he", "if", "in", "is", "it",
    "me", "my", "no", "of", "on", "or", "so", "to", "up", "us", "we",
})


def _alnum_lower(text: str) -> str:
    return "".join(ch.lower() for ch in text if ch.isalnum())


def join_compound_vocabulary(text: str, vocabulary: tuple[str, ...] | list[str]) -> str:
    """Join 2-3 adjacent plain words matching a mixed-case or technical hyphenated vocabulary term."""
    by_alnum: dict[str, str] = {}
    for raw in vocabulary:
        term = raw.strip()
        if not term or any(c.isspace() or c in "@/\\:" for c in term):
            continue
        mixed_case = any(c.isupper() for c in term[1:]) and any(c.islower() for c in term)
        hyphenated = "-" in term and not term.startswith("-") and not term.endswith("-")
        short_id = any(c.isdigit() for c in term) and any(c.isalpha() for c in term)
        if not (mixed_case or hyphenated or short_id):
            continue
        key = _alnum_lower(term)
        if len(key) >= 5 or (3 <= len(key) <= 4 and key not in _SHORT_STOPWORDS):
            by_alnum.setdefault(key, term)
    if not by_alnum or not text:
        return text

    def join_line(line: str) -> str:
        lead_len = len(line) - len(line.lstrip(" "))
        trimmed = line[lead_len:]
        if not trimmed:
            return line
        tokens = trimmed.split(" ")
        out: list[str] = []
        i = 0
        while i < len(tokens):
            matched = None
            for span in (3, 2):
                if i + span > len(tokens):
                    continue
                chunk = tokens[i:i + span]
                first = chunk[0]
                fl = len(first) - len(first.lstrip(_OPENERS_STRIP))
                lead, fcore = first[:fl], first[fl:]
                if not fcore or not fcore.isalnum():
                    continue
                if any(not mid or not mid.isalnum() for mid in chunk[1:-1]):
                    continue
                last = chunk[-1]
                trimmed_last = last.rstrip(",.?!;:)]}\"”")
                trail = last[len(trimmed_last):]
                poss = ""
                if trimmed_last.endswith("'s"):
                    lcore, poss = trimmed_last[:-2], "'s"
                elif trimmed_last.endswith("’s"):
                    lcore, poss = trimmed_last[:-2], "’s"
                else:
                    lcore = trimmed_last
                if not lcore or not lcore.isalnum():
                    continue
                key = _alnum_lower(fcore) + "".join(_alnum_lower(m) for m in chunk[1:-1]) + _alnum_lower(lcore)
                if len(key) < 5:
                    cores = [fcore, *chunk[1:-1], lcore]
                    if any(len(c) >= 2 and c.lower() in _SHORT_STOPWORDS for c in cores):
                        continue
                    if all(len(c) == 1 for c in cores) and len(cores) < 3:
                        continue
                canonical = by_alnum.get(key)
                if canonical is not None:
                    matched = (f"{lead}{canonical}{poss}{trail}", span)
                    break
            if matched:
                out.append(matched[0])
                i += matched[1]
            else:
                out.append(tokens[i])
                i += 1
        return line[:lead_len] + " ".join(out)

    return _outside_code(text, lambda seg: "\n".join(join_line(line) for line in seg.split("\n")))


def normalize_mixed_dot_emails(text: str) -> str:
    if "." not in text:
        return text

    def _norm_plain(seg: str) -> str:
        if "." not in seg:
            return seg

        def replace(m: re.Match[str]) -> str:
            start, end = m.span()
            if start > 0 and not (seg[start - 1].isspace() or seg[start - 1] in _OPENERS_STRIP):
                return m.group(0)
            if end < len(seg) and not (seg[end].isspace() or seg[end] in _EDGE_PUNCT):
                return m.group(0)
            local = m.group(1).lower()
            segments = local.split(".")
            if not any(len(s) >= 2 for s in segments) or segments[-1] in _LOCAL_BLOCKED_SUFFIXES:
                return m.group(0)
            domain = _SPOKEN_DOT.sub(".", m.group(2)).lower()
            if "." not in domain or domain.rsplit(".", 1)[-1] not in _EMAIL_TLDS:
                return m.group(0)
            return f"{local}@{domain}"

        return _MIXED_DOT_EMAIL.sub(replace, seg)

    return _outside_code(text, _norm_plain)


def _edit_distance_1(a: str, b: str) -> bool:
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    i = j = diffs = 0
    while i < len(short) and j < len(long_):
        if short[i] == long_[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def align_email_handles(text: str) -> str:
    if "@" not in text:
        return text
    tokens = text.split()
    names: list[tuple[str, str]] = []
    for a, b in zip(tokens, tokens[1:]):
        first = a.lstrip(_OPENERS_STRIP)
        second = b.rstrip(_EDGE_PUNCT)
        if second.endswith(("'s", "’s")):
            second = second[:-2]
        if (
            len(first) >= 3 and first[0].isupper() and first[1:].islower() and first.isalpha()
            and len(second) >= 4 and second[0].isupper() and second[1:].islower() and second.isalpha()
        ):
            pair = (first.lower(), second.lower())
            if pair not in names:
                names.append(pair)
    if not names:
        return text

    def replace(m: re.Match[str]) -> str:
        raw_first, raw_last, domain = m.group(1), m.group(2), m.group(3)
        fl, ll = raw_first.lower(), raw_last.lower()
        if (fl, ll) in names:
            return m.group(0)
        matches = [last for first, last in names if first == fl and _edit_distance_1(ll, last)]
        if len(matches) != 1:
            return m.group(0)
        target = matches[0]
        if raw_last.isupper():
            aligned = target.upper()
        elif raw_last[0].isupper() and raw_last[1:].islower():
            aligned = target[0].upper() + target[1:]
        else:
            aligned = target
        return f"{raw_first}.{aligned}@{domain}"

    return _EMAIL_HANDLE.sub(replace, text)


_COMPOUND_FILE_MIDDLES = frozenset({
    "config", "d", "gen", "generated", "min", "module", "pb", "spec", "stories", "test",
})
_DEV_OPEN_WRAPPERS = "([{\"'“‘`"
_DEV_CLOSE_PUNCT = ",.?!;:)]}\"'”’`"
_VER_CARDINALS: dict[str, tuple[int, bool]] = {
    "zero": (0, False), "one": (1, False), "two": (2, False), "three": (3, False),
    "four": (4, False), "five": (5, False), "six": (6, False), "seven": (7, False),
    "eight": (8, False), "nine": (9, False), "ten": (10, False), "eleven": (11, False),
    "twelve": (12, False), "thirteen": (13, False), "fourteen": (14, False),
    "fifteen": (15, False), "sixteen": (16, False), "seventeen": (17, False),
    "eighteen": (18, False), "nineteen": (19, False), "twenty": (20, True),
    "thirty": (30, True), "forty": (40, True), "fifty": (50, True),
    "sixty": (60, True), "seventy": (70, True), "eighty": (80, True), "ninety": (90, True),
}
_VER_ONES_NZ = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
}


def _is_numeric_ver_seg(core: str) -> bool:
    parts = core.split(".")
    return 1 <= len(parts) <= 2 and all(1 <= len(p) <= 4 and p.isascii() and p.isdigit() for p in parts)


def _spoken_ver_cardinal(word: str) -> tuple[int, bool] | None:
    low = word.lower()
    if "-" in low:
        left, _, right = low.partition("-")
        head = _VER_CARDINALS.get(left)
        ones = _VER_ONES_NZ.get(right)
        if head and head[1] and ones is not None:
            return head[0] + ones, False
        return None
    return _VER_CARDINALS.get(low)


def _split_line_spaces(line: str) -> list[tuple[str, str]]:
    pieces: list[tuple[str, str]] = []
    i = 0
    n = len(line)
    while i < n:
        g0 = i
        while i < n and line[i] in (" ", "\t"):
            i += 1
        t0 = i
        while i < n and line[i] not in (" ", "\t"):
            i += 1
        if t0 < i:
            pieces.append((line[g0:t0], line[t0:i]))
        elif g0 < i:
            pieces.append((line[g0:i], ""))
    return pieces


def _parse_ver_num_at(pieces: list[tuple[str, str]], idx: int, require_space: bool) -> tuple[str, int, str] | None:
    if idx >= len(pieces):
        return None
    gap, raw = pieces[idx]
    if (require_space and gap != " ") or not raw or raw[0] in _DEV_OPEN_WRAPPERS:
        return None
    core = raw.rstrip(_DEV_CLOSE_PUNCT)
    trail = raw[len(core):]
    if not core:
        return None
    if _is_numeric_ver_seg(core):
        return core, 1, trail
    card = _spoken_ver_cardinal(core)
    if card and card[1] and not trail and idx + 1 < len(pieces):
        ngap, nraw = pieces[idx + 1]
        if ngap == " " and nraw and nraw[0] not in _DEV_OPEN_WRAPPERS:
            ncore = nraw.rstrip(_DEV_CLOSE_PUNCT)
            ntrail = nraw[len(ncore):]
            ones = _VER_ONES_NZ.get(ncore.lower())
            if ones is not None:
                return str(card[0] + ones), 2, ntrail
    if card:
        return str(card[0]), 1, trail
    return None


def _is_valid_filename_stem(stem: str) -> bool:
    if not stem or "@" in stem or "://" in stem or ".." in stem:
        return False
    if "/" in stem:
        dir_part, _, base = stem.rpartition("/")
        if not dir_part or not all(c.isascii() and (c.isalnum() or c in "_-./") for c in dir_part):
            return False
    else:
        base = stem
    if not (2 <= len(base) <= 64):
        return False
    if not (base[0].isascii() and (base[0].isalnum() or base[0] == "_")):
        return False
    if not (base[-1].isascii() and base[-1].isalnum()):
        return False
    if not all(c.isascii() and (c.isalnum() or c in "_-.") for c in base):
        return False
    if not any(c.isascii() and c.isalpha() for c in base):
        return False
    return base.lower() not in _PROSE_STEM_STOP


def _followed_by_spoken_tld(pieces: list[tuple[str, str]], next_idx: int, trail: str) -> bool:
    if trail or next_idx + 1 >= len(pieces):
        return False
    dot_gap, dot_tok = pieces[next_idx]
    tld_gap, tld_tok = pieces[next_idx + 1]
    if dot_gap != " " or dot_tok.lower() != "dot" or tld_gap != " ":
        return False
    return tld_tok.rstrip(_DEV_CLOSE_PUNCT).lower() in _EMAIL_TLDS


def normalize_developer_tokens(text: str) -> str:
    """Join spoken versions ('v two dot one' -> 'v2.1') and code filenames ('main dot rs' -> 'main.rs')."""
    if "dot" not in text.lower():
        return text

    def clean_line(line: str) -> str:
        pieces = _split_line_spaces(line)
        if len(pieces) < 3:
            return line
        out: list[str] = []
        i = 0
        while i < len(pieces):
            gap, tok = pieces[i]
            if tok:
                lead_len = len(tok) - len(tok.lstrip(_DEV_OPEN_WRAPPERS))
                lead, head = tok[:lead_len], tok[lead_len:]
                # 1. Spoken version ("v two dot one", "v2 dot 1", "version 2 dot 1")
                ver_match = None
                prefix = None
                cursor = i
                segments: list[str] = []
                if head in ("v", "V"):
                    parsed = _parse_ver_num_at(pieces, i + 1, True)
                    if parsed and not parsed[2]:
                        prefix, cursor, segments = head, i + 1 + parsed[1], [parsed[0]]
                elif head.lower() == "version" and head.isalpha():
                    parsed = _parse_ver_num_at(pieces, i + 1, True)
                    if parsed and not parsed[2]:
                        prefix, cursor, segments = f"{head} ", i + 1 + parsed[1], [parsed[0]]
                elif len(head) >= 2 and head[0] in ("v", "V") and _is_numeric_ver_seg(head[1:]):
                    prefix, cursor, segments = head[0], i + 1, [head[1:]]
                if prefix is not None:
                    dots = 0
                    final_trail = ""
                    while dots < 3 and cursor < len(pieces):
                        dg, dt = pieces[cursor]
                        if dg != " " or dt.lower() != "dot":
                            break
                        parsed = _parse_ver_num_at(pieces, cursor + 1, True)
                        if not parsed:
                            break
                        segments.append(parsed[0])
                        cursor += 1 + parsed[1]
                        dots += 1
                        final_trail = parsed[2]
                        if final_trail:
                            break
                    if dots > 0:
                        ver_match = (f"{lead}{prefix}{'.'.join(segments)}{final_trail}", cursor - i)
                if ver_match is not None:
                    out.append(gap)
                    out.append(ver_match[0])
                    i += ver_match[1]
                    continue

                # 2. Spoken code extension ("main dot rs", "types dot d dot ts", "`src/rune_hud dot wgsl`")
                if (
                    i + 2 < len(pieces)
                    and _is_valid_filename_stem(head)
                    and pieces[i + 1][0] == " " and pieces[i + 1][1].lower() == "dot"
                    and pieces[i + 2][0] == " " and pieces[i + 2][1] and pieces[i + 2][1][0] not in _DEV_OPEN_WRAPPERS
                ):
                    tok2 = pieces[i + 2][1]
                    mid_lower = tok2.lower()
                    if (
                        mid_lower in _COMPOUND_FILE_MIDDLES
                        and i + 4 < len(pieces)
                        and pieces[i + 3][0] == " " and pieces[i + 3][1].lower() == "dot"
                        and pieces[i + 4][0] == " " and pieces[i + 4][1] and pieces[i + 4][1][0] not in _DEV_OPEN_WRAPPERS
                    ):
                        tok4 = pieces[i + 4][1]
                        ec4 = tok4.rstrip(_DEV_CLOSE_PUNCT)
                        tr4 = tok4[len(ec4):]
                        if ec4.lower() in _DEV_EXTENSIONS and not _followed_by_spoken_tld(pieces, i + 5, tr4):
                            out.append(gap)
                            out.append(f"{lead}{head}.{mid_lower}.{ec4.lower()}{tr4}")
                            i += 5
                            continue
                    ec2 = tok2.rstrip(_DEV_CLOSE_PUNCT)
                    tr2 = tok2[len(ec2):]
                    if ec2.lower() in _DEV_EXTENSIONS and not _followed_by_spoken_tld(pieces, i + 3, tr2):
                        out.append(gap)
                        out.append(f"{lead}{head}.{ec2.lower()}{tr2}")
                        i += 3
                        continue
            out.append(gap)
            out.append(tok)
            i += 1
        return "".join(out)

    return _outside_code(text, lambda seg: "\n".join(clean_line(line) for line in seg.split("\n")))


# --- Deterministic English casing & false-break repair (port of english_casing.rs) ---

_ABBREVIATIONS = frozenset({
    "al", "am", "approx", "apr", "apt", "assn", "aug", "ave", "bldg", "blvd", "bros", "ca",
    "capt", "cf", "ch", "cm", "co", "col", "corp", "ct", "dec", "dept", "dr", "ed", "eds", "eg",
    "est", "et", "etc", "ext", "feb", "fig", "figs", "fl", "fri", "ft", "gen", "gov", "hon",
    "hr", "hrs", "ibid", "ie", "inc", "jan", "jr", "jul", "jun", "kg", "km", "lb", "lbs", "llc",
    "ln", "lt", "ltd", "mar", "max", "mg", "mi", "min", "mm", "mon", "mr", "mrs", "ms", "mt",
    "mx", "no", "nos", "nov", "oct", "oz", "plc", "pm", "pp", "prof", "pt", "rd", "rep", "rev",
    "sat", "sc", "sec", "sen", "sep", "sept", "seq", "sgt", "sq", "sr", "st", "ste", "sun",
    "thu", "thur", "thurs", "tue", "tues", "v", "viz", "vol", "vols", "vs", "wed",
})
_CLI_ONLY = frozenset({
    "bunx", "chmod", "chown", "journalctl", "kubectl", "mkdir", "npm", "npx", "pnpm",
    "podman", "pytest", "rustc", "rustup", "sudo", "systemctl",
})
_CLI_SUBCOMMANDS = frozenset({
    "branch", "build", "check", "checkout", "clippy", "clone", "commit", "diff", "fetch",
    "fmt", "install", "log", "merge", "nextest", "pull", "push", "rebase", "run", "stash",
    "status", "test",
})
_NON_PRONOUN_I_PREV = frozenset({
    "appendix", "chapter", "char", "const", "f32", "f64", "flag", "for", "i16", "i32", "i64",
    "i8", "idx", "index", "int", "isize", "item", "let", "letter", "mut", "option", "param",
    "parameter", "part", "section", "size_t", "u16", "u32", "u64", "u8", "uint", "usize",
    "var", "variable", "vol.", "volume",
})
_PURE_CONTINUATIONS = frozenset({
    "about", "above", "across", "against", "along", "although", "among", "and", "around", "at",
    "because", "before", "behind", "below", "beneath", "beside", "besides", "between", "beyond",
    "but", "by", "despite", "during", "except", "for", "from", "in", "inside", "into", "just",
    "near", "nor", "of", "off", "on", "onto", "or", "outside", "over", "per", "since", "though",
    "through", "throughout", "to", "toward", "towards", "under", "underneath", "unless", "unlike",
    "until", "unto", "upon", "via", "whereas", "whether", "while", "with", "within", "without", "yet",
})
_TRAILING_SUBORDINATORS = frozenset({"although", "because", "unless", "until", "whereas"})
_SENTENCE_INIT_FUNC = frozenset({
    "and", "but", "for", "he", "here", "i", "it", "nor", "or", "she", "so", "that", "there",
    "these", "they", "this", "those", "we", "yet", "you",
})
_I_CONTRACTIONS = frozenset({"i'm", "i'll", "i've", "i'd", "i’m", "i’ll", "i’ve", "i’d"})
_I_UPPER = frozenset({"I", "I'm", "I'll", "I've", "I'd", "I’m", "I’ll", "I’ve", "I’d"})


def _ends_prose_sentence(prev: str, line_start: bool) -> bool:
    stem = prev.rstrip("\"'”’)]}»")
    if stem.endswith(("?", "!")):
        return "://" not in stem
    if not stem.endswith(".") or stem.endswith("..") or "…" in stem:
        return False
    clean = stem[:-1].lstrip("([{\"'“‘«")
    if not clean or clean.startswith("-"):
        return False
    if len(clean) == 1 and clean.isascii() and clean.isalpha():
        return False
    if line_start and clean.isdigit():
        return False
    if "." in clean and all(0 < len(s) <= 3 and s.isascii() and s.isalpha() for s in clean.split(".")):
        return False
    return clean.lower() not in _ABBREVIATIONS


def _is_lower_prose(word: str) -> bool:
    if not word or not (word[0].isascii() and word[0].islower() and word[-1].isascii() and word[-1].islower()):
        return False
    apos = 0
    for ch in word:
        if ch.isascii() and ch.islower():
            continue
        if ch in ("'", "’"):
            apos += 1
            if apos > 1:
                return False
            continue
        return False
    return True


def _is_single_title(word: str) -> bool:
    return len(word) >= 2 and word[0].isascii() and word[0].isupper() and all(c.isascii() and c.islower() for c in word[1:])


def apply_english_casing(text: str, vocabulary: tuple[str, ...] | list[str] = ()) -> str:
    """Deterministic English casing and split-subordinator repair (port of hex english_casing.rs)."""
    if not text:
        return text
    cap_terms = {
        part.lower()
        for term in vocabulary
        for part in [next((p for p in re.split(r"[^A-Za-z0-9]+", term) if p), "")]
        if part and part[0].isupper()
    }
    # Tokenize preserving char spans and shared Markdown fenced / inline code protection.
    raw_lines = text.split("\n")
    fenced_lines = fenced_line_mask(raw_lines)
    spans: list[tuple[int, int, bool, bool]] = []
    line_offset = 0
    for line_idx, line in enumerate(raw_lines):
        line_fenced = fenced_lines[line_idx]
        line_start = True
        in_inline = False
        idx = 0
        line_len = len(line)
        while idx < line_len:
            if line[idx].isspace():
                idx += 1
                continue
            start = idx
            tok_code = line_fenced or in_inline
            while idx < line_len and not line[idx].isspace():
                if not line_fenced and line[idx] == "`":
                    if in_inline:
                        tok_code = True
                        in_inline = False
                    else:
                        bt = line.find("`", idx + 1)
                        if bt != -1:
                            tok_code = True
                            in_inline = True
                idx += 1
            spans.append((line_offset + start, line_offset + idx, line_start, tok_code))
            line_start = False
        line_offset += line_len + 1

    if not spans:
        return text
    words = [text[s:e] for s, e, _, _ in spans]
    changed = False

    # 0. Join split trailing subordinate clauses ("layout. Until we confirm it works.")
    for i in range(1, len(words)):
        if spans[i][3] or spans[i - 1][3] or spans[i][2]:
            continue
        prev = words[i - 1]
        if not prev.endswith(".") or not (len(prev) >= 2 and prev[-2].isascii() and prev[-2].islower()):
            continue
        if not _ends_prose_sentence(prev, spans[i - 1][2]):
            continue
        opener = words[i]
        if not _is_single_title(opener) or opener.lower() not in _TRAILING_SUBORDINATORS:
            continue
        clause_words = 0
        ok = True
        for j in range(i + 1, len(words)):
            if spans[j][3] or spans[j][2]:
                ok = False
                break
            clause_words += 1
            core = words[j].rstrip("\"'”’)]}»")
            if any(c in core for c in ",;:?—") or core.endswith("..."):
                ok = False
                break
            if core.endswith((".", "!")):
                break
        if ok and clause_words >= 2:
            words[i - 1] = prev[:-1]
            words[i] = opener.lower()
            changed = True

    # 1. Standalone pronoun "i" and contractions
    for i, tok in enumerate(words):
        if spans[i][3]:
            continue
        lead_len = len(tok) - len(tok.lstrip('("“'))
        lead = tok[:lead_len]
        rest = tok[lead_len:]
        core = rest.rstrip(',.?!;:"”)')
        trail = rest[len(core):]
        if core != "i" and core not in _I_CONTRACTIONS:
            continue
        if core == "i":
            if ("(" in lead and ")" in trail) or trail.startswith(":") or (spans[i][2] and trail == "." and i + 1 < len(words)):
                continue
            if i > 0:
                prev = words[i - 1]
                if prev.endswith(("=", "+", "-", "*", "/", "%", "<", ">", "&", "|", "^", "[", "{", "!=", "::", "->", "=>")) or prev == "!":
                    continue
                if prev.lstrip("([{\"'“‘").lower() in _NON_PRONOUN_I_PREV:
                    continue
            if i + 1 < len(words) and words[i + 1].startswith(("=", "<", ">", "+", "-", "*", "/", "%", "[", "]", "{", "}", "&", "|", "^", "!=", "::", "..")):
                continue
        words[i] = f"{lead}I{core[1:]}{trail}"
        changed = True

    # 2. Stray mid-sentence capitals on pure continuations
    for i in range(1, len(words) - 1):
        if spans[i][3] or spans[i][2] or spans[i - 1][3] or spans[i + 1][2]:
            continue
        tok = words[i]
        core, trail = (tok[:-1], ",") if tok.endswith(",") else (tok, "")
        if not _is_single_title(core) or core.lower() not in _PURE_CONTINUATIONS or core.lower() in cap_terms:
            continue
        prev_core = words[i - 1].rstrip(",").lstrip('("“')
        prev_at_start = (i - 1 == 0) or spans[i - 1][2] or (i >= 2 and _ends_prose_sentence(words[i - 2], spans[i - 2][2]))
        prev_ok = (
            _is_lower_prose(prev_core)
            or prev_core in _I_UPPER
            or (prev_at_start and _is_single_title(prev_core) and prev_core.lower() in _SENTENCE_INIT_FUNC)
        )
        if not prev_ok:
            continue
        next_core = words[i + 1].lstrip('("“').rstrip(',?!;:"”)]').rstrip(".")
        if not next_core or not (next_core[0].isascii() and next_core[0].islower() or next_core in _I_UPPER or sum(c.isupper() for c in next_core) >= 2):
            continue
        if next_core in ("the", "a", "an") and i + 2 < len(words) and not spans[i + 2][2]:
            n2 = words[i + 2].rstrip(',?!;:"”)]').rstrip(".")
            if _is_single_title(n2):
                continue
        words[i] = core.lower() + trail
        changed = True

    # 3. Capitalize lowercase prose after sentence terminators
    for i in range(1, len(words)):
        if spans[i][3] or spans[i - 1][3]:
            continue
        if not _ends_prose_sentence(words[i - 1], spans[i - 1][2]):
            continue
        nxt = words[i]
        lead_len = len(nxt) - len(nxt.lstrip('"“'))
        lead = nxt[:lead_len]
        rest = nxt[lead_len:]
        rest_no_close = rest.rstrip(',?!;:"”)]')
        core = rest_no_close[:-1] if rest_no_close.endswith(".") and "." not in rest_no_close[:-1] else rest_no_close
        trail = rest[len(core):]
        if not _is_lower_prose(core) or core in ("etc", "vs") or core in _CLI_ONLY:
            continue
        if core in ("git", "cargo") and i + 1 < len(words) and (words[i + 1].startswith("-") or words[i + 1] in _CLI_SUBCOMMANDS):
            continue
        words[i] = f"{lead}{core[0].upper()}{core[1:]}{trail}"
        changed = True

    if not changed:
        return text
    out: list[str] = []
    prev_end = 0
    for (s, e, _, _), word in zip(spans, words):
        out.append(text[prev_end:s])
        out.append(word)
        prev_end = e
    out.append(text[prev_end:])
    return "".join(out)
