"""ADR-106 (PRIV-01): which sentences ask to forget, what they name, and what else they say."""

from __future__ import annotations

import pytest

from memspine.core.forget_request import forget_target, is_forget_request, split_request

REQUESTS = [
    ("Forget that I live in Porto.", "I live in Porto", ""),
    ("Forget I live in Porto", "I live in Porto", ""),
    ("forget that i live in porto", "i live in porto", ""),
    ("Please forget my old home address.", "my old home address", ""),
    ("Please forget what I said about my ex.", "my ex", ""),
    ("Can you forget my phone number?", "my phone number", ""),
    ("Could you please forget my birthday?", "my birthday", ""),
    ("Don't remember my home address.", "my home address", ""),
    ("Please don’t remember that I was ill.", "I was ill", ""),
    ("Don't save this: my salary is 50 thousand.", "my salary is 50 thousand", ""),
    ("Stop using my old job title.", "my old job title", ""),
    ("Delete that from your memory, please.", "", ""),
    ("Remove my address from your memory.", "my address", ""),
    ("Forget what I just said.", "", ""),
    ("Forget that.", "", ""),
    ("Ok, forget that please.", "", ""),
    ("Forget about my trip to Rome!", "my trip to Rome", ""),
    ("Forget that Bob called me.", "Bob called me", ""),
    ("Forget that I live in Porto, I moved to Lisbon.", "I live in Porto", "I moved to Lisbon."),
    (
        "Forget that I live in Porto, Portugal. I like tea.",
        "I live in Porto, Portugal",
        "I like tea.",
    ),
    ("I like tea. Forget my address.", "my address", "I like tea."),
    ("My salary is 50 thousand. Don't store that.", "", "My salary is 50 thousand."),
    (
        "Forget that I like jazz because I like rock now.",
        "I like jazz",
        "I like rock now.",
    ),
]

NOT_REQUESTS = [
    "I always forget my keys.",
    "I forget that I live here sometimes.",
    "Don't forget I like tea.",
    "Never forget that I love you.",
    "Did you forget that I called?",
    "How could you forget my birthday?",
    "Forget it.",
    "Forget it, I moved to Lisbon.",
    "Forget that movie, it was bad.",
    "Forget about the meeting tomorrow.",
    "She said, forget that I exist.",
    "He told me to forget my ex.",
    "I don't remember where I put the charger.",
    "Don't remember where it is.",
    "Delete that file from the folder.",
    "Remove my name from the guest list.",
    "Don't save the file yet.",
    "Don't keep me waiting.",
    "Stop using the car.",
    "I deleted the app last week.",
    "Remember the milk!",
    "",
]


@pytest.mark.parametrize(("text", "target", "rest"), REQUESTS)
def test_a_request_names_its_target_and_leaves_the_rest(text: str, target: str, rest: str) -> None:
    assert is_forget_request(text)
    assert forget_target(text) == target
    assert split_request(text)[1] == rest


@pytest.mark.parametrize("text", NOT_REQUESTS)
def test_other_sentences_ask_for_nothing(text: str) -> None:
    assert not is_forget_request(text)
    assert split_request(text) == ("", text)


def test_two_requests_in_one_message_are_both_taken_out() -> None:
    request, rest = split_request("Forget my address. I like tea. Forget that I live in Porto.")
    assert "address" in request and "Porto" in request
    assert rest == "I like tea."
