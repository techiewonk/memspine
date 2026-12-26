"""ADR-106: secrets said in ordinary words are masked; talk about passwords and codes is not."""

from __future__ import annotations

import pytest

from memspine.trust.redaction import redact

SECRETS = [
    ("My password is hunter2swordfish.", "hunter2swordfish"),
    ("my password is swordfish", "swordfish"),
    ("My password is swordfish and my dog is Rex.", "swordfish"),
    ('The wifi password is "blue river".', "blue river"),
    ("Password: Tr0ub4dor&3", "Tr0ub4dor&3"),
    ("The password for the wifi is now Sunny-Day9!", "Sunny-Day9"),
    ("I changed my password to marigold77", "marigold77"),
    ("I set the password of my laptop to kingfisher.", "kingfisher"),
    ("my passphrase is correct horse battery staple", "horse battery"),
    ("hunter2 is my password", "hunter2"),
    ("Use marigold77 as the wifi password.", "marigold77"),
    ("api_key: abcd1234efgh5678", "abcd1234efgh5678"),
    ("My API key is abcd1234efgh", "abcd1234efgh"),
    ("The access token is q7Rt-88xZ_2", "q7Rt-88xZ_2"),
    ("My card is 4111 1111 1111 1111.", "4111 1111 1111 1111"),
    ("pay with 5500-0000-0000-0004 please", "5500-0000-0000-0004"),
    ("The CVV is 123", "123"),
    ("The door code is 482163.", "482163"),
    ("The code for the garage door is 4821#", "4821"),
    ("code to the front gate: 7719", "7719"),
    ("Our alarm code changed to 9034.", "9034"),
    ("PIN 4821", "4821"),
    ("My PIN is 4821 and I live in Porto", "4821"),
    ("my pin is four eight two one", "four eight two one"),
    ("My PIN number is 4 8 2 1.", "4 8 2 1"),
    ("4821 is my PIN", "4821"),
    ("Use 7719 as the door code", "7719"),
    ("The code is 482163.", "482163"),
    ("Your verification code is 302918", "302918"),
    ("the safe combination is 12-34-56", "12-34-56"),
    ("My recovery codes are 1234-5678, 9876-5432 and 1111-2222.", "9876-5432"),
    ("my seed phrase is apple river stone cloud lamp tiger", "stone cloud"),
    ("The PIN code of my card is 560012", "560012"),
    ("My PIN is 482 163.", "163"),
    ("My password for the bank is marigold77 and the PIN is 9034", "9034"),
    ("Remember the combination to the locker is 7-14-21", "7-14-21"),
    ("My new wifi password: guest", "guest"),
    ("PASSWORD IS HUNTER2X", "HUNTER2X"),
]

HARMLESS = [
    "The password is easy to forget.",
    "My password is too long.",
    "The password is wrong.",
    "My password expired yesterday.",
    "The password is required by the bank.",
    "My password is 12 characters long.",
    "The password is 1200 characters long",
    "I keep my password in a manager.",
    "I forgot my password again.",
    "My password was compromised.",
    "I set my password to expire.",
    "What is the password?",
    "Is this the password?",
    "My password manager is Bitwarden.",
    "The password policy is ISO27001.",
    "The password is on the fridge.",
    "My zip code is 94107.",
    "The area code is 4155.",
    "The country code is 351.",
    "The error code is 5003.",
    "The promo code is SAVE20.",
    "The dress code is black tie.",
    "My booking code is 48213.",
    "I wrote 5000 lines of code.",
    "The source code is on GitHub.",
    "The PIN code of my area is 560012.",
    "I live in Bangalore, pin code 560 012.",
    "My PIN is 4 digits.",
    "He put a pin in the map in 2019.",
    "The door code is broken.",
    "We moved the key to the safe in 2021.",
    "The key to success is 100 hours of practice.",
    "My phone number is 415 555 0123.",
    "Write to ana@example.com or call +351 912 345 678.",
    "I live at 42 Palm Grove Street, Apt 3B.",
    "Order 1234567890123456 has shipped.",
    "The combination of tea and 2 lemons is good.",
    "Chapter 4 is my favourite, and 2019 is my best year.",
    "Security is the key to trust.",
    "Remember to change the password to the wifi tomorrow.",
    "I need a new password for my laptop today.",
    "We talked about the door code on 12 March 2024.",
    "I share my password with nobody.",
    "The code was written in 2019.",
    "This passport is my key to 30 countries.",
    "Ana has the pass for 2 days.",
    "The token economy grew 300% in 2021.",
    "The access was granted at 1430.",
]


@pytest.mark.parametrize(("sentence", "secret"), SECRETS)
def test_a_spoken_secret_is_masked(sentence: str, secret: str) -> None:
    masked, kinds = redact(sentence)
    assert secret not in masked and kinds
    assert redact(masked)[0] == masked, "masking twice changes nothing"


@pytest.mark.parametrize("sentence", HARMLESS)
def test_a_harmless_sentence_stays_whole(sentence: str) -> None:
    assert redact(sentence) == (sentence, [])


def test_the_rest_of_the_sentence_is_kept() -> None:
    masked, _ = redact("My PIN is 4821 and I live in Porto.")
    assert masked == "My PIN is [REDACTED:code] and I live in Porto."


@pytest.mark.parametrize(
    ("sentence", "secrets"),
    [
        ("My password's Tiger!99", ["Tiger!99"]),
        ("the password I use is Kestrel99", ["Kestrel99"]),
        ("My password is blue whale.", ["blue whale"]),
        ("pw: Kestrel99", ["Kestrel99"]),
        ("pw is Kestrel99", ["Kestrel99"]),
        ("my pass: Kestrel99", ["Kestrel99"]),
        ("wifi pass: Merlin42x", ["Merlin42x"]),
        ("Kestrel99 is the password of the wifi", ["Kestrel99"]),
        ("4821 is the door code of the office", ["4821"]),
        ("Pass: Kestrel99", ["Kestrel99"]),
        ("The combination is 12-34-56", ["12-34-56"]),
        ("My recovery phrase is apple river stone cloud lamp tiger", ["stone cloud"]),
        ("my api key is abcdefghijklmnop", ["abcdefghijklmnop"]),
        ("I changed my password from OldBird1 to NewBird2", ["OldBird1", "NewBird2"]),
        ("passwords: Alpha11 and Bravo22", ["Alpha11", "Bravo22"]),
    ],
)
def test_more_ways_to_say_a_secret(sentence: str, secrets: list[str]) -> None:
    masked, _ = redact(sentence)
    assert not [s for s in secrets if s in masked], masked


@pytest.mark.parametrize(
    "sentence",
    [
        "the code is 2000 lines long",
        "Our code was 1998 when we wrote it",
        "the building code 2021 requires sprinklers",
        "10 pins 2023 was great",
        "Friend was the password in the film",
        "The IMEI is 490154203237518.",
        "My password is really weak.",
        "My password is known already.",
        "My team's combination is 4-3-3",
        "Mountain pass: 2400m high",
        "Bus pass: monthly2024",
        "My passwords: Netflix, Hulu and HBO2",
        "I moved my passwords from LastPass to 1Password",
        "The secret key is internationalization",
        "The screen code 1920x1080 is wrong",
    ],
)
def test_more_harmless_sentences(sentence: str) -> None:
    assert redact(sentence) == (sentence, [])
