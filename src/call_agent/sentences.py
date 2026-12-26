"""Cut a stream of text deltas into speakable pieces."""

import re

# End punctuation followed by a space, so "3.5" and "example.com" stay whole.
_END = re.compile(r"[.!?…]+[\"')\]]*\s+")
_ABBREVIATIONS = ("mr.", "mrs.", "ms.", "dr.", "e.g.", "i.e.", "no.")


class SentenceSplitter:
    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, delta: str) -> list[str]:
        self._buffer += delta
        sentences, start = [], 0
        for match in _END.finditer(self._buffer):
            sentence = self._buffer[start : match.end()].strip()
            if sentence.lower().endswith(_ABBREVIATIONS):
                continue
            sentences.append(sentence)
            start = match.end()
        self._buffer = self._buffer[start:]
        return sentences

    def flush(self) -> list[str]:
        rest, self._buffer = self._buffer.strip(), ""
        return [rest] if rest else []
