"""What came out of a conversation, and whether to believe it."""

import re
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any


class Result(StrEnum):
    CONFIRMED = "confirmed"  # agreed to what the call was about
    DECLINED = "declined"
    CALLBACK = "callback"
    PERSON = "person"  # wants a human, or needs one
    VOICEMAIL = "voicemail"
    UNCLEAR = "unclear"


@dataclass(frozen=True)
class Outcome:
    result: Result
    summary: str
    quote: str = ""  # the caller's words that show the result
    when: datetime | None = None  # what day and time was agreed, or when to call back
    do_not_call: bool = False

    def as_json(self) -> dict[str, Any]:
        return {
            "result": self.result,
            "summary": self.summary,
            "quote": self.quote,
            "when": self.when.isoformat() if self.when else None,
            "do_not_call": self.do_not_call,
        }


_NO_MORE_CALLS = re.compile(
    r"\b(stop calling|(do not|don'?t|never) (ever )?(call|phone|ring) (me|us|this number|here)?"
    r" ?(again|any ?more|ever)|(take|remove) (me|us|my number|this number) (off|from)"
    r"|не (дзвоніть|телефонуйте)( мені| сюди| нам)? більше"
    r"|більше( мені| сюди| нам)? не (дзвоніть|телефонуйте)|видаліть мій номер)"
    # "Don't call me again until Friday" is a request to call on Friday.
    r"(?!\s+(until|till|before|today|tonight|tomorrow|this|сьогодні|завтра|зараз|до|цього)\b)",
    re.IGNORECASE,
)


def said_by_caller(transcript: list[dict[str, Any]]) -> list[str]:
    return [line["text"] for line in transcript if line["role"] == "caller"]


def verified(outcome: Outcome, transcript: list[dict[str, Any]], now: datetime) -> Outcome:
    """A model can imagine things. Whatever changes what we do next is checked here."""
    heard = said_by_caller(transcript)
    if refusal := next(
        (text for text in heard if _NO_MORE_CALLS.search(text.replace("’", "'"))), None
    ):
        # Too important to depend on a model.
        outcome = Outcome(
            Result.DECLINED, "Asked not to be called again", refusal, do_not_call=True
        )
    needs_proof = outcome.do_not_call or outcome.result in (
        Result.CONFIRMED,
        Result.DECLINED,
        Result.CALLBACK,
    )
    if needs_proof and not _was_said(outcome.quote, heard):
        return Outcome(Result.UNCLEAR, "The result is not backed by what the person said")
    if outcome.when and not (0 <= (outcome.when - now).total_seconds() <= 60 * 86400):
        outcome = replace(outcome, when=None)
    if outcome.result == Result.CALLBACK and outcome.when is None and not outcome.do_not_call:
        return replace(
            outcome, result=Result.PERSON, summary=f"{outcome.summary} (no exact time given)"
        )
    return outcome


def _was_said(quote: str, heard: list[str]) -> bool:
    words = _words(quote)
    if len(words.split()) < 3:
        # "Yes" proves nothing if it was "I can't say yes": short quotes must be whole phrases.
        phrases = [part for text in heard for part in (text, *re.split(r"[.,;:!?…]", text))]
        return bool(words) and words in map(_words, phrases)
    return any(f" {words} " in f" {_words(text)} " for text in heard)


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))
