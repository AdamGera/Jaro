"""Remove high-confidence English disfluencies without rewriting the transcript."""

import re


_WORD = re.compile(r"[\w]+")
_WORD_END = r"(?=[,.!?]?(?:\s|$))"
_PAUSE = r"[ \t]*(?:…|\.{3}|—)[ \t]*"
_SUBJECT = r"i|you|he|she|we|they"
_AUXILIARY = r"did|do|does|was|were|have|has|had|can|could|will|would|should"
# A spoken "no wait" introduces a repair and is not a negation of the next value.
_NEGATED_PIVOT = re.compile(
    r"(?:\b(?:not|never|without|no(?!,?[ \t]+wait\b))\b|n['’]t\b)[^.!?;\r\n]*$", re.I,
)
_SENTENCE_START = re.compile(r"(?:^|[.!?]\s+)\s*$")
# Repeats of content words, emphatic words and grammatically repeated words stay.
_REPEAT = re.compile(
    rf"(?<!\S)(?P<drop>(?P<word>i|you|we|they|he|she|the|a|an|of|for|with)"
    rf",?[ \t]+)(?=(?P=word){_WORD_END})",
    re.I,
)
_CONTRACTION_REPEAT = re.compile(
    rf"(?<!\S)(?P<drop>(?P<stem>don|doesn|didn|isn|aren|wasn|weren|can|couldn|won|wouldn|shouldn)"
    rf"['’]t[ \t]+)(?P<keep>(?P=stem)['’]t){_WORD_END}", re.I,
)
_CONTRACTION_RESTART = re.compile(
    rf"(?<!\S)(?P<drop>(?:{_AUXILIARY})[ \t]+(?P<subject>{_SUBJECT}))[,—][ \t]+"
    rf"(?P<keep>(?P=subject)['’](?:re|m|s|ll|ve|d)){_WORD_END}", re.I,
)
_FALSE_STARTS = (
    re.compile(
        rf"(?<!\S)(?P<drop>(?:{_AUXILIARY})[ \t]+(?P<subject>{_SUBJECT}){_PAUSE})"
        rf"(?=(?:{_AUXILIARY})[ \t]+(?P=subject){_WORD_END})", re.I,
    ),
    re.compile(
        rf"(?<!\S)(?P<drop>(?P<subject>{_SUBJECT})[ \t]+(?:am|are|was|were)[ \t]+"
        rf"(?:going|trying|about)[ \t]+to{_PAUSE})(?=(?P=subject){_WORD_END})", re.I,
    ),
)
_FILLER = re.compile(r"(?<!\S)(?P<drop>um+|uh+|erm+)(?:,?[ \t]+|(?=\s|$))", re.I)
# The recognizer can punctuate the correction cue as its own short sentence.
_CORRECTION = r"[,.;][ \t]+(?:no,?[ \t]+wait|make[ \t]+that|i[ \t]+meant)[,.]?[ \t]+"
_CORRECTIONS = tuple(
    re.compile(rf"(?<!\S)(?P<drop>{kind}){_CORRECTION}(?=(?:{kind}){_WORD_END})", re.I)
    for kind in (
        r"[+\-−]?\d+(?:[.,]\d+)?",
        r"monday|tuesday|wednesday|thursday|friday|saturday|sunday",
    )
)


def english_dictation(languages):
    return len(languages) == 1 and languages[0].lower().partition("-")[0] in ("en", "english")


def clean_speech(text, vocabulary):
    protected = {word.casefold() for term in vocabulary for word in _WORD.findall(term)}

    def remove(match):
        dropped = match["drop"]
        # A title-cased hesitation needs its comma. Keep names like "Um told me".
        if match.re is _FILLER and dropped[0].isupper() and not match[0][len(dropped):].startswith(","):
            return match[0]
        for word in _WORD.findall(dropped):
            if word.casefold() in protected or (word.isupper() and word != "I"):
                return match[0]
        if match.re in _CORRECTIONS and _NEGATED_PIVOT.search(match.string, 0, match.start()):
            return match[0]
        if match.re in (_CONTRACTION_REPEAT, _CONTRACTION_RESTART):
            start = _SENTENCE_START.search(match.string, 0, match.start())
            if not start and match.re is _CONTRACTION_RESTART:
                return match[0]
            kept = match["keep"]
            return kept[0].upper() + kept[1:] if start else kept
        return ""

    # Match repairs and restarts before taking out their surrounding hesitation.
    cleaned = text
    for rule in (*_CORRECTIONS, *_FALSE_STARTS, _CONTRACTION_RESTART, _REPEAT, _CONTRACTION_REPEAT):
        cleaned = rule.sub(remove, cleaned)
    leading = _FILLER.match(cleaned)
    recapitalize = leading is not None and cleaned[0].isupper() and remove(leading) == ""
    cleaned = _FILLER.sub(remove, cleaned)
    if recapitalize and cleaned:
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned if cleaned.strip() else text
