"""What an agent reads never carries a credential: by the name it sits under, or by its shape."""

import pytest

from backend.harness.masking import MARK, contains_mask, mask_args, mask_config, mask_text, mask_value


@pytest.mark.parametrize("name", [
    "DB_PASSWORD", "PGPASSWORD", "API_KEY", "apiToken", "CLIENT_SECRET", "AUTH", "REDIS_PWD", "SIGNING_SALT",
    "STRIPE_KEY", "SESSION_COOKIE", "SMTP_CREDENTIALS", "DB_DSN", "SLACK_WEBHOOK_URL", "ADMIN_PIN",
])
def test_a_value_under_a_secret_name_is_hidden(name):
    assert mask_value(name, "hunter2") == MARK


@pytest.mark.parametrize("name,value", [
    ("LOG_LEVEL", "debug"), ("POOL_SIZE", "20"), ("AUTH_ENABLED", "true"), ("TOKEN_FILE", "/var/run/token"),
    ("AUTH_URL", "http://auth.shop.svc:8080/verify"), ("DB_HOST", "db.shop.svc.cluster.local"),
    ("JAVA_OPTS", "-XX:+UseG1GC -XX:InitiatingHeapOccupancyPercent=45 -Xmx512m"), ("MODE", ""),
])
def test_ordinary_settings_stay_readable(name, value):
    assert mask_value(name, value) == value


@pytest.mark.parametrize("value", [
    "postgres://app:hunter2@db:5432/shop",
    "amqp://guest:p@ss@rabbit/vhost",
    "https://ghp-like-token-value@github.com/org/repo",
    "app:hunter2@tcp(db:3306)/shop",
    "Server=db;User Id=app;Password=hunter2;",
    "Bearer abcdefghijklmnop123456",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.c2lnbmF0dXJlLXZhbHVl",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
    "xox" + "b-123456789012-abcdefghijkl",
    "Zk3Lq9TnB7xWm2Rv8YcHd4Pf6JsA1GuE",
    "0123456789abcdef0123456789abcdef01234567",
])
def test_a_value_shaped_like_a_credential_is_hidden_whatever_its_name(value):
    seen = mask_value("CONNECTION", value) if "Password" in value else mask_value("SETTING", value)
    assert MARK in seen
    for secret in ("hunter2", "p@ss", "MIIEowIBAAKCAQEA", "Zk3Lq9TnB7xWm2Rv8Yc", "abcdefghijklmnop123456",
                   "ghp-like-token-value", "0123456789abcdef0123456789abcdef"):
        assert secret not in seen


def test_the_host_of_a_url_with_a_password_stays_readable():
    assert mask_value("DATABASE_URL", "postgres://app:hunter2@db:5432/shop") == f"postgres://{MARK}@db:5432/shop"


@pytest.mark.parametrize("args", [
    ["--password", "hunter2"], ["--api-key=hunter2"], ["redis-server", "--requirepass", "hunter2"],
    ["redis-cli", "-a", "hunter2", "ping"], ["mysql", "-uroot", "-phunter2"], ["curl", "-u", "admin:hunter2", "http://x"],
    ["sh", "-c", "export DB_PASSWORD=hunter2 && ./run"], ["sh", "-c", "redis-cli -a hunter2 ping"],
    ["sshpass", "-p", "hunter2", "ssh", "host"], ["curl", "-H", "X-Api-Key: hunter2", "http://x"],
    ["./app", "PASSWORD=hunter2"],
])
def test_a_password_on_a_command_line_is_hidden(args):
    out = mask_args(args)
    assert len(out) == len(args)
    assert "hunter2" not in " ".join(out) and MARK in " ".join(out)


def test_the_program_given_in_command_is_known_to_its_args():
    assert mask_args(["-a", "hunter2"], program="redis-cli") == ["-a", MARK]


def test_ordinary_arguments_stay_readable():
    args = ["--port", "8080", "--config=/etc/app/config.yaml", "-p", "8080", "serve", "--log-level=info"]
    assert mask_args(args) == args


def test_a_config_file_keeps_its_shape_and_loses_its_secrets():
    text = "\n".join([
        "server:",
        "  port: 8080",
        "  password: correct horse battery",
        "  private_key: |",
        "    abcdef",
        "    ghijkl",
        "  host: db",
        "requirepass hunter2",
        "- name: DB_PASSWORD",
        "  value: hunter2",
        '{"token": "hunter2", "user": "app"}',
        "<password>hunter2</password>",
        "url = redis://:hunter2@cache:6379/0",
    ])
    out = mask_config("app.yaml", text)
    for secret in ("hunter2", "correct horse", "abcdef", "ghijkl"):
        assert secret not in out
    assert "port: 8080" in out and "host: db" in out and '"user": "app"' in out and "cache:6379" in out


@pytest.mark.parametrize("key,value", [
    ("password", "hunter2"), ("api-key.txt", "hunter2"), ("tls.key", "hunter2"), ("db-password.conf", "hunter2"),
])
def test_a_config_entry_named_for_a_secret_is_hidden_whole(key, value):
    assert mask_config(key, value) == MARK


def test_a_kubeconfig_inside_a_config_map_is_hidden():
    out = mask_config("config", "users:\n- user:\n    client-key-data: aGVsbG8=\n    token: hunter2\n")
    assert "aGVsbG8" not in out and "hunter2" not in out


def test_a_change_that_carries_the_mask_is_noticed():
    assert contains_mask({"args": ["--password", MARK]}) and contains_mask([f"postgres://{MARK}@db"])
    assert not contains_mask({"args": ["--port", "80"], "n": 3, "none": None})


def test_mask_text_leaves_prose_alone():
    text = "Back-off restarting failed container app in pod checkout-7d9f8b6c5d-x2x9z_shop"
    assert mask_text(text) == text
