"""What a person, a log or a config file can hold, and what must be left of it: nothing of the secret, and the rest as it was."""

import time

import pytest

from backend.harness.masking import mask_config, mask_text, mask_value
from backend.harness.redaction import redact_note, redact_text

S = "Hunter2-geheim"  # the secret in every example

EVERYWHERE = [
    # in quotes of either kind, as Python, YAML, JSON and shells write them
    f"password='{S}'", f"{{'password': '{S}'}}", f"connect(host='db', password='{S}')", f"DB_PASSWORD='{S}'", f"token: '{S}'",
    f'password="{S}"', f'"client_secret" : "{S}"', f"export API_KEY='{S}'", f"db password='{S}' for payments",
    # with spaces in it, and with the other kind of quote
    f"password='my {S} pass'", f'password: "my {S} pass"', f"password=\"it's {S}\"", f"password='say \"{S}\"'", f'"password": "a\\"{S}"',
    # the header, whatever scheme it names
    f"Authorization: Token {S}", f"Authorization: ApiKey {S}", f"authorization: Bearer {S}", f"'Authorization': 'Token {S}'",
    f'"Authorization": "ApiKey {S}"', f"Authorization={S}", f"Proxy-Authorization: Basic {S}", f"-H 'Authorization: Token {S}'",
    f"Authorization: AWS4-HMAC-SHA256 Credential=AK/2026, SignedHeaders=host, Signature={S}",
    f'Authorization: Digest username="bob", realm="x", response="{S}"',
    # cookies
    f"Cookie: session={S}", f"Cookie: theme=dark; sid={S}; lang=de", f"set-cookie: sid={S}; Path=/; HttpOnly", f"'Cookie': 'sid={S}'",
    # addresses
    f"redis://:{S}@cache:6379/0", f"postgres://bob:{S}@db/shop", f"amqp://bob:{S}@mq:5672",
]
SHAPES = ["npm_" + "a1B2" * 9, "glpat-" + "x1Y2z" * 4, "sk_live_" + "4eC39HqLyjWD", "rk_test_" + "4eC39HqLyjWD", "SG." + "a1B2c3D4" * 3 + "." + "e5F6g7H8" * 4,
          "https://hooks.slack.com/services/T000/B000/XXXXyyyy", "https://discord.com/api/webhooks/123/abcDEF", "dop_v1_" + "0a1b" * 16,
          # Google's keys since May 2026, a login, a secret and a refresh token of it; other models; Cloudflare's since April 2026
          "AQ.Ab8" + "aB3_" * 12, "ya29.a0" + "Xy9-" * 20, "GOCSPX-" + "a1B2" * 7, "1//0" + "a1B2" * 12, "AIza" + "a1B2C" * 7, "sk-ant-usr-1" + "a1B2" * 22,
          "xai-" + "a1B2" * 20, "pplx-" + "a1B2" * 12, "csk-" + "a1b2" * 12, "r8_" + "a1B2" * 9, "nvapi-" + "a1B2" * 16, "ABSK" + "a1B2" * 32 + "=",
          "cfut_" + "a1B2" * 12, "cfat_" + "a1B2" * 12, "cfk_" + "a1B2" * 12, "dp.st.prd." + "a1B2" * 11, "tskey-auth-" + "a1B2" * 4 + "-" + "a1B2" * 8,
          "123456789:AA" + "a1B2" * 8 + "x"]
NOTES = [f"docker login -u bob -p {S} registry.example.com", f"docker login registry.example.com -p '{S}'", f"mysql -uroot -p{S} shop",
         f"curl -u bob:{S} https://x/", f"redis-cli -h cache -a {S} ping", f"helm registry login ghcr.io -u x --password {S}",
         f"the db password is {S}", f"PGPASSWORD={S} psql"]


@pytest.mark.parametrize("text", EVERYWHERE)
@pytest.mark.parametrize("hide", [lambda t: redact_text(t)[0], lambda t: redact_note(t)[0], mask_text, lambda t: mask_text(t, random=False)],
                         ids=["reports", "notes", "cluster", "logs"])
def test_no_way_of_writing_it_lets_a_secret_through(text, hide):
    assert S not in hide(text) and "[REDACTED]" in hide(text)
    assert hide(hide(text)) == hide(text)  # and a second time changes nothing


@pytest.mark.parametrize("token", SHAPES)
def test_a_token_is_known_by_its_shape(token):
    for hide in (lambda t: redact_text(t)[0], lambda t: redact_note(t)[0], mask_text):
        out = hide(f"use {token} for that")
        assert token not in out and out.startswith("use ") and out.endswith(" for that")


@pytest.mark.parametrize("text", NOTES)
def test_a_command_in_a_note_loses_its_password(text):
    out, n = redact_note(text)
    assert S not in out and n >= 1, out


def test_the_rest_of_the_sentence_stays():
    assert redact_text("connect(host='db', password='x1', port=5432)")[0] == "connect(host='db', password='[REDACTED]', port=5432)"
    assert redact_text("{'user': 'bob', 'password': 'x1', 'db': 'shop'}")[0] == "{'user': 'bob', 'password': '[REDACTED]', 'db': 'shop'}"
    assert redact_text("Authorization: Token abc123def GET /orders 200")[0] == "Authorization: Token [REDACTED] GET /orders 200"
    assert redact_note("restart checkout first; the password='x1 y2' is in the vault")[0] == "restart checkout first; the password='[REDACTED]' is in the vault"


@pytest.mark.parametrize("text", [
    "unauthorized: authentication required", "kubectl logs web -p", "mysql -p 3306 is wrong", "http://auth:8080/healthz", "it's the token's owner",
    "tokens per second: it isn't the limit", "don't touch the auth service, it's slow", "the cookie jar fills up", "docker run -p 8080:80 web",
    "password=''", 'password: ""', "https://example.com/a@b", "curl -u is needed", "author='sam'"])
def test_what_is_no_secret_stays_readable(text):
    assert redact_text(text)[0] == text and redact_note(text)[0] == text


@pytest.mark.parametrize("text", ["password='" * 20_000, "Authorization: " * 20_000, "Cookie: a=b; " * 20_000, "password='" + "x" * 300_000, "'" * 200_000,
                                  "docker login " * 20_000, "://:" * 50_000, "token: \"" + "\\" * 200_000, "npm_" * 50_000],
                         ids=["names", "headers", "cookies", "a long value", "quotes", "logins", "addresses", "backslashes", "tokens"])
def test_it_takes_no_time_whatever_the_text(text):
    began = time.perf_counter()
    redact_note(text)
    assert time.perf_counter() - began < 3


@pytest.mark.parametrize("piece", ["a.token-", "password", "https://", "unauthorized-", "echo x | ", "--token ", '{"name":"token","value":"', "cookie: ", "eyJ."])
def test_a_long_value_made_to_be_slow_is_not(piece):
    """Whoever can write into a cluster can write 100,000 letters into a variable: the program must not stand still over it."""
    text = (piece * (100_000 // len(piece))) + "="
    for look in (lambda t: mask_value("X", t), lambda t: redact_note(t), lambda t: mask_config("app.conf", t)):
        began = time.perf_counter()
        look(text)
        assert time.perf_counter() - began < 6  # it was more than fifteen; now it is a fraction of one
