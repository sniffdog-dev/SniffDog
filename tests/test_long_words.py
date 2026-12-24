"""One long word in a log (a token, an image, a file in base64) must not stop the program, and nothing is hidden less for it."""

import time

import pytest

from backend.harness.masking import mask_text
from backend.harness.redaction import redact_text

WORDS = {"letters": "a" * 60_000, "hex": "0123456789abcdef" * 3_750, "dots": "a.b-" * 5_000, "dashes": "a-" * 5_000, "flags": "--a" * 4_000,
         "backslashes": "\\" * 20_000, "names": "token" * 1_500, "names and values": 'token="' * 3_000, "url": "https://" + "a" * 60_000}


@pytest.mark.parametrize("word", WORDS.values(), ids=WORDS)
def test_a_long_word_takes_no_time(word):
    began = time.perf_counter()
    mask_text(f"GET /img {word} 200")
    mask_text(word, random=False)
    redact_text(word)
    assert time.perf_counter() - began < 5  # it was minutes; generous, for a busy machine


@pytest.mark.parametrize("text, gone", [
    ("DB_PASSWORD=hunter2", "hunter2"), ('{\\"password\\":\\"hunter2\\"}', "hunter2"), ("X-Api-Key abc123", "abc123"),
    ("step 1\\n--password hunter2", "hunter2"), ("unauthorized.token=hunter2", "hunter2"), ("tokens: [hunter2, hunter3]", "hunter2"),
    ("-https://admin:hunter2@db/x", "hunter2"), (f"{'a' * 5000}_password=hunter2", "hunter2"), ("shop:hunter2@tcp(db:3306)/shop", "hunter2"),
    ("export MY_TOKEN hunter2", "hunter2"),
])
def test_what_was_hidden_stays_hidden(text, gone):
    assert gone not in mask_text(text) and "[REDACTED]" in mask_text(text)


def test_an_answer_that_says_unauthorized_is_no_secret():
    assert mask_text("unauthorized: authentication required", random=False) == "unauthorized: authentication required"
