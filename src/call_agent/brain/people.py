"""Test people for trying a campaign without a phone line. The numbers match the extensions in
`asterisk/etc/extensions.conf`: 60xx answer, 61xx are busy once, 62xx never answer."""

from dataclasses import dataclass

from .scripted import Turn


@dataclass(frozen=True)
class Person:
    turns: tuple[Turn, ...]

    @property
    def phrases(self) -> list[str]:
        return [turn.heard for turn in self.turns]


def _says(heard: str, reply: str) -> Person:
    return Person((Turn(heard, reply, end=True),))


_YES = "Wonderful, see you then. Goodbye!"
_SORRY = "I understand. Thank you for telling me. Goodbye!"
_COLLEAGUE = "Of course, a colleague will call you. Goodbye!"

PEOPLE = {
    "6001": _says("Great, I will come tomorrow at 17:00.", _YES),
    "6002": Person(
        (
            Turn("Until what time are you open?", "We are open from nine to six."),
            Turn("Perfect, I will be there tomorrow at 12:30.", _YES, end=True),
        )
    ),
    "6003": _says("This is a bad time, please call me tomorrow at 10:00.", "I will. Goodbye!"),
    "6004": _says("I want to talk to a real person about the price.", _COLLEAGUE),
    "6005": _says("Sure, tomorrow at 9:15.", _YES),
    "6006": _says("Please stop calling me.", "I am sorry. We will not call again. Goodbye!"),
    "6007": _says("I don't need it, I have bought a new bike.", _SORRY),
    "6008": _says("Yes, tomorrow at 16:00 is fine.", _YES),
    "6009": _says("You have reached Hanna. Leave a message after the tone.", "Goodbye!"),
    "6010": _says("Great, my son will pick it up tomorrow at 14:00.", _YES),
    "6011": _says("Hm, well, let me see.", "Please call us when you know. Goodbye!"),
    "6012": _says("Sounds good, tomorrow at 11:00.", _YES),
    "6101": _says("Yes, I will come tomorrow at 15:00.", _YES),
    "6102": _says("Sure, see you tomorrow at 10:30.", _YES),
    "6103": _says("My brakes were not repaired, I want to complain.", _COLLEAGUE),
}
