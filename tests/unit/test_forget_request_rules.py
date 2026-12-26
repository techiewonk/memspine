"""ADR-106 (PRIV-01): which sentences ask to forget, what they name, and what else they say."""

from __future__ import annotations

import pytest

from memspine.core.forget_request import (
    EVERYTHING,
    asks_about_own_message,
    forget_target,
    forget_targets,
    is_forget_request,
    split_request,
)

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
    ("I want you to forget that I live in Porto.", "I live in Porto", ""),
    ("I'd like you to forget my address.", "my address", ""),
    ("Could you please delete my address?", "my address", ""),
    ("Delete my address.", "my address", ""),
    ("You can forget my address.", "my address", ""),
    ("Hi Sam, forget that I live in Porto.", "I live in Porto", ""),
    ("Btw forget that I live in Porto.", "I live in Porto", ""),
    ("Forget where I live.", "where I live", ""),
    ("Forget everything.", "", ""),
    ("Forget everything about me.", "", ""),
    ("Forget everything I told you.", "", ""),
    ("Forget my address and my phone number.", "my address; my phone number", ""),
    (
        "Forget that I live in Porto and that I work at Acme.",
        "I live in Porto; I work at Acme",
        "",
    ),
    ("Forget that, I moved to Braga.", "", "I moved to Braga."),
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
    "Don't remember my PIN. Do you know it?",
    "Don't remember my locker code, can you tell me?",
    "Forget about Paris, let's go to Rome instead.",
    "Forget about dinner, I already ate.",
    "Forget about work for a minute and tell me a joke.",
    "Forget everything, let's dance!",
    "Forget that! What a goal!",
    "Forget everything! We won the lottery!",
    "Forget everything. Let's start the quiz.",
    "Forget I asked.",
    "Forget my manners, how are you?",
    "Stop using my laptop!",
    "Do not store my bike outside.",
    "Never save my seat.",
    "Delete that app from the memory stick.",
    "Delete my old bike from the photo.",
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


def test_everything_is_a_target_of_its_own_and_just_said_is_not() -> None:
    assert forget_targets("Forget everything about me.") == [EVERYTHING]
    assert forget_targets("Forget everything I told you.") == [EVERYTHING]
    assert forget_targets("Forget everything I just said.") == [""]


def test_a_pointer_means_its_own_message_only_when_something_stands_before_it() -> None:
    assert asks_about_own_message("My salary is 50 thousand. Don't store that.")
    assert not asks_about_own_message("Forget that, I moved to Braga.")
    assert not asks_about_own_message("I like tea. Forget my address.")


@pytest.mark.parametrize(
    ("text", "targets"),
    [
        ("Erase that I live in Porto.", ["I live in Porto"]),
        ("Forget how much I earn.", ["how much I earn"]),
        ("Delete my messages.", [EVERYTHING]),
        ("Can you delete all my messages?", [EVERYTHING]),
        ("Delete my messages, please.", [EVERYTHING]),
        ("Please delete all my data.", [EVERYTHING]),
        ("Delete my last message.", [""]),
    ],
)
def test_more_requests(text: str, targets: list[str]) -> None:
    assert is_forget_request(text)
    assert forget_targets(text) == targets


@pytest.mark.parametrize(
    "text",
    [
        "Delete my browser history.",
        "Forget my family history.",
        "Remove my medical history.",
        "Forget my vacation memories.",
        "Wipe my phone data.",
        "Delete my work conversations.",
    ],
)
def test_one_kind_of_history_is_not_everything(text: str) -> None:
    assert EVERYTHING not in forget_targets(text)
