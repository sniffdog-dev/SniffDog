"""The installers verify the release signature: the keys they embed agree, and the fake release signs."""

import base64
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from release import fake_release

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / "sniffdog-landing" / "public" / "install.sh"
INSTALL_PS1 = ROOT / "sniffdog-landing" / "public" / "install.ps1"
RELEASE_YML = ROOT / ".github" / "workflows" / "release.yml"
needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="openssl is not installed")


def _der(data: bytes, pos: int = 0):
    """One DER element at `pos`: (tag, content, position after it)."""
    tag, first = data[pos], data[pos + 1]
    pos += 2
    if first & 0x80:
        count = first & 0x7F
        length = int.from_bytes(data[pos:pos + count], "big")
        pos += count
    else:
        length = first
    return tag, data[pos:pos + length], pos + length


def _rsa_parts(pem: str) -> tuple[bytes, bytes]:
    """Modulus and exponent (big-endian, no leading zero) of a PEM SubjectPublicKeyInfo RSA key."""
    der = base64.b64decode("".join(line for line in pem.splitlines() if not line.startswith("-----")))
    _, spki, _ = _der(der)
    _, _, after_algorithm = _der(spki)
    _, bits, _ = _der(spki, after_algorithm)
    _, rsa_key, _ = _der(bits[1:])  # the bit string starts with its unused-bits byte
    _, modulus, after_modulus = _der(rsa_key)
    _, exponent, _ = _der(rsa_key, after_modulus)
    return modulus.lstrip(b"\0"), exponent.lstrip(b"\0")


def _embedded_pem() -> str:
    found = re.search(r'RELEASE_PUBKEY="(-----BEGIN PUBLIC KEY-----.*?-----END PUBLIC KEY-----)"',
                      INSTALL_SH.read_text(encoding="utf-8"), re.S)
    assert found, "install.sh has no embedded release public key"
    return found.group(1)


def test_both_installers_embed_the_same_release_key():
    modulus, exponent = _rsa_parts(_embedded_pem())
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")
    assert len(modulus) * 8 == 3072
    assert f'$ReleaseKeyModulus = "{base64.b64encode(modulus).decode()}"' in ps1
    assert f'$ReleaseKeyExponent = "{base64.b64encode(exponent).decode()}"' in ps1


def test_the_test_key_override_needs_the_test_server_override():
    sh = INSTALL_SH.read_text(encoding="utf-8")
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")
    assert re.search(r'\[ -n "\$\{SNIFFDOG_RELEASES_API:-\}" \] && \[ -n "\$\{SNIFFDOG_RELEASE_PUBKEY:-\}" \]', sh)
    assert "$env:SNIFFDOG_RELEASES_API -and $env:SNIFFDOG_RELEASE_PUBKEY_MODULUS" in ps1


def test_the_workflow_signs_and_publishes_the_signature():
    yml = RELEASE_YML.read_text(encoding="utf-8")
    assert "RELEASE_SIGNING_KEY" in yml
    assert "dist/SHA256SUMS dist/SHA256SUMS.sig" in yml


@needs_openssl
def test_fake_release_signs_its_checksums(tmp_path):
    dist, keys = tmp_path / "dist", tmp_path / "keys"
    dist.mkdir()
    (dist / "sniffdog-0.0.0-cp311-cp311-linux_x86_64.whl").write_bytes(b"wheel")
    fake_release.prepare(dist, 8765, keys)
    verify = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(keys / "test-pubkey.pem"),
                             "-signature", str(dist / "SHA256SUMS.sig"), str(dist / "SHA256SUMS")],
                            capture_output=True, text=True)
    assert verify.returncode == 0, verify.stderr
    (dist / "SHA256SUMS").write_bytes((dist / "SHA256SUMS").read_bytes() + b"# tampered\n")
    tampered = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(keys / "test-pubkey.pem"),
                               "-signature", str(dist / "SHA256SUMS.sig"), str(dist / "SHA256SUMS")],
                              capture_output=True, text=True)
    assert tampered.returncode != 0
    assert '"SHA256SUMS.sig"' in (dist / "releases" / "latest").read_text(encoding="utf-8")
    modulus, _ = _rsa_parts((keys / "test-pubkey.pem").read_text(encoding="ascii"))
    assert (keys / "test-pubkey.modulus").read_text(encoding="ascii") == base64.b64encode(modulus).decode()


# ── what they ask of uv ──

@pytest.fixture
def machine(tmp_path):
    """A release on localhost, and a machine whose uv is a stand-in that writes down what it is asked for."""
    if not shutil.which("openssl"):
        pytest.skip("openssl is not installed")
    import threading
    from functools import partial
    from http.server import ThreadingHTTPServer

    dist, keys, bin_ = tmp_path / "dist", tmp_path / "keys", tmp_path / "bin"
    for folder in (dist, bin_):
        folder.mkdir()
    for tag in ("linux_x86_64", "win_amd64"):
        (dist / f"sniffdog-0.0.0-cp311-cp311-{tag}.whl").write_bytes(b"wheel")
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(fake_release.Handler, directory=str(dist)))
    fake_release.prepare(dist, server.server_address[1], keys)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log = tmp_path / "uv.txt"
    body = tmp_path / "uv.py"
    body.write_text(f"""import os, sys
args = sys.argv[1:]
if args[:2] == ["tool", "dir"]:
    print(os.getenv("ELSEWHERE") or {str(bin_)!r}); sys.exit()
if args[:2] == ["tool", "update-shell"]:
    sys.exit(int(os.getenv("NO_SHELL_FILE") or 0))
if args[:2] == ["tool", "install"]:
    with open({str(log)!r}, "a") as f:
        f.write(" ".join(args[2:]) + "|" + os.getenv("UV_NATIVE_TLS", "") + "\\n")
    if "--exclude-newer" in args and os.getenv("MIRROR"):
        sys.stderr.write("error: No solution found\\n  this mirror knows no dates\\n"); sys.exit(1)
""", encoding="utf-8")
    env = {**os.environ, "SNIFFDOG_RELEASES_API": f"http://127.0.0.1:{server.server_address[1]}/releases", "CI": "1",
           "SNIFFDOG_RELEASE_PUBKEY": (keys / "test-pubkey.pem").as_posix(), "SNIFFDOG_TELEMETRY": "off",
           "SNIFFDOG_RELEASE_PUBKEY_MODULUS": (keys / "test-pubkey.modulus").read_text(), "SNIFFDOG_HOME": str(tmp_path / "home")}

    def asked() -> list[str]:
        return log.read_text().splitlines()

    yield bin_, body, env, asked
    server.shutdown()


def _too_often(env):
    """GitHub's API answers this address no more; the pages of the release still do."""
    host = env["SNIFFDOG_RELEASES_API"].rsplit("/", 1)[0]
    return {**env, "SNIFFDOG_RELEASES_API": f"{host}/refused", "SNIFFDOG_RELEASES_SITE": f"{host}/pages"}


def _what_uv_was_asked(run, asked):
    done = run()
    assert done.returncode == 0, done.stdout + done.stderr
    [first] = asked()
    assert "--compile-bytecode" in first and "--exclude-newer 20" in first and first.split("|")[0].endswith(".whl")


def _programs(folder, **texts):
    folder.mkdir(exist_ok=True)
    for name, text in texts.items():
        (folder / name).write_text(f"#!/bin/sh\n{text}\n", encoding="utf-8", newline="\n")
        (folder / name).chmod(0o755)


@pytest.fixture
def linux(machine):
    """``run(**env)``: the shell installer on that machine. Nothing it does reaches any other host."""
    bin_, body, env, asked = machine
    sh, curl = shutil.which("sh"), shutil.which("curl")
    if not sh or not curl:
        pytest.skip("no sh or curl here")
    _programs(bin_, uv=f'exec "{Path(sys.executable).as_posix()}" "{body.as_posix()}" "$@"', sniffdog="echo sniffdog 0.0.0",
              uname='[ "$1" = -m ] && echo x86_64 || echo Linux', pgrep="exit 1",
              curl=f'case "$*" in *127.0.0.1*) exec "{Path(curl).as_posix()}" "$@" ;; *) echo "$*" >> "{(bin_ / "sent.txt").as_posix()}"; exit 7 ;; esac')
    env["PATH"] = os.pathsep.join([str(bin_), env["PATH"]])

    def run(first="", **more):
        path = os.pathsep.join([str(first), env["PATH"]]) if first else env["PATH"]
        return subprocess.run([sh, INSTALL_SH.as_posix()], env={**env, "PATH": path, **more}, capture_output=True, text=True, timeout=120)

    return run


def test_install_sh_takes_the_packages_of_the_release_day_and_falls_back(machine, linux):
    _, _, env, asked = machine
    run = linux
    _what_uv_was_asked(run, asked)
    env["MIRROR"] = "1"
    again = run()
    assert again.returncode == 0 and "No solution" not in again.stdout + again.stderr, again.stderr
    assert "--exclude-newer" not in asked()[-1] and asked()[-1].endswith("|true")


def test_install_sh_works_where_github_has_been_asked_too_often(machine, linux):
    _, _, env, asked = machine
    _what_uv_was_asked(lambda: linux(**_too_often(env)), asked)
    gone = linux(**{**_too_often(env), "SNIFFDOG_VERSION": "v9.9.9"})
    assert gone.returncode == 1 and "couldn't read release v9.9.9 from GitHub" in gone.stderr


def test_install_sh_names_another_sniffdog_that_comes_first(tmp_path, linux):
    assert "Careful" not in linux().stdout
    _programs(tmp_path / "old", sniffdog="echo sniffdog 0.2.1")
    said = linux(first=tmp_path / "old").stdout
    assert "another Sniffdog comes first in your PATH" in said and "/old/sniffdog" in said and "pip uninstall sniffdog" in said


def test_install_sh_only_says_added_when_it_was(tmp_path, linux):
    elsewhere = (tmp_path / "elsewhere").as_posix()
    assert f"Added {elsewhere} to your PATH" in linux(ELSEWHERE=elsewhere).stdout
    failed = linux(ELSEWHERE=elsewhere, NO_SHELL_FILE="1").stdout
    assert "Added" not in failed and f'export PATH="{elsewhere}:$PATH"' in failed


def test_install_sh_says_that_it_counts_and_whether_something_still_runs(machine, linux):
    bin_ = machine[0]
    quiet = linux().stdout
    assert "counted" not in quiet and "restart" not in quiet and not (bin_ / "sent.txt").exists()
    _programs(bin_, pgrep="echo 4711")
    said = linux(CI="", GITHUB_ACTIONS="", SNIFFDOG_TELEMETRY="on").stdout
    assert "This install was counted: version, system and processor, nothing else" in said and "Restart Claude Code, Cursor or any other agent" in said
    sent = (bin_ / "sent.txt").read_text()
    assert sent.count("v1/events") == 1 and '"version":"0.0.0"' in sent and "127.0.0.1" not in sent


@pytest.mark.parametrize("system, tools, says", [
    ("Linux", {"getconf": "echo glibc 2.31"}, "needs glibc 2.34 or newer, and this Linux has 2.31"),
    ("Linux", {"getconf": "exit 1", "ldd": 'echo "musl libc (x86_64)" >&2; exit 1'}, "doesn't run on Alpine"),
    ("Darwin", {"sw_vers": "echo 12.7.4"}, "needs macOS 13 or newer, and this is macOS 12.7.4"),
    ("Linux", {"getconf": "echo glibc 2.34"}, ""), ("Linux", {"getconf": "exit 1", "ldd": "exit 1"}, ""),
    ("Darwin", {"sw_vers": "echo 13.0"}, ""), ("Darwin", {"sw_vers": "echo 26.1"}, ""),
])
def test_install_sh_says_what_it_can_not_run_on_before_it_downloads(tmp_path, system, tools, says):
    sh = shutil.which("sh")
    if not sh:
        pytest.skip("no sh here")
    for name, text in {**tools, "uname": f'[ "$1" = -m ] && echo x86_64 || echo {system}',
                       "curl": 'echo "asked for $*" >&2; exit 22'}.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{text}\n", encoding="utf-8", newline="\n")
        (tmp_path / name).chmod(0o755)
    env = {**os.environ, "PATH": os.pathsep.join([str(tmp_path), os.environ["PATH"]])}
    ran = subprocess.run([sh, INSTALL_SH.as_posix()], env=env, capture_output=True, text=True, timeout=60)
    assert ran.returncode == 1
    if says:
        assert says in ran.stderr and "Nothing was installed" in ran.stderr and "asked for" not in ran.stderr
    else:
        assert "couldn't read the latest release" in ran.stderr, "a system that can run it is not turned away"


def test_the_installer_and_the_docs_name_the_same_systems():
    docs = (ROOT / "sniffdog-landing" / "src" / "pages" / "Docs.tsx").read_text(encoding="utf-8")
    script = INSTALL_SH.read_text(encoding="utf-8")
    for need in ("macOS 13", "glibc 2.34"):
        assert f"{need} or newer" in script and need in " ".join(docs.split())


@pytest.mark.skipif(os.name != "nt", reason="the Windows installer")
@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_install_ps1_takes_the_packages_of_the_release_day_and_falls_back(machine, shell):
    bin_, body, env, asked = machine
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    (bin_ / "uv.cmd").write_text(f'@"{sys.executable}" "{body}" %*\r\n', encoding="utf-8")
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "where.exe", bin_ / "sniffdog.exe")  # only has to be a program
    env["PATH"] = os.pathsep.join([str(bin_), env["PATH"]])

    def run():
        return subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(INSTALL_PS1)], env=env,
                              capture_output=True, text=True, timeout=120)

    _what_uv_was_asked(run, asked)
    env["MIRROR"] = "1"
    again = run()
    assert again.returncode == 0 and "Sniffdog is installed" in again.stdout, again.stdout + again.stderr
    assert "--exclude-newer" not in asked()[-1] and asked()[-1].endswith("|true") and "Careful" not in again.stdout
    del env["MIRROR"]
    env.update(_too_often(env))
    pages = run()
    assert pages.returncode == 0 and "Signature OK" in pages.stdout, pages.stdout + pages.stderr
    assert "--exclude-newer 20" in asked()[-1]


@pytest.mark.skipif(os.name != "nt", reason="the Windows installer")
def test_install_ps1_touches_nothing_while_sniffdog_runs(machine):
    """Windows can't replace a program that runs (the MCP server of an agent), and uv would stop halfway."""
    bin_, body, env, asked = machine
    (bin_ / "uv.cmd").write_text(f'@"{sys.executable}" "{body}" %*\r\n', encoding="utf-8")
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "ping.exe", bin_ / "sniffdog.exe")
    env["PATH"] = os.pathsep.join([str(bin_), env["PATH"]])
    running = subprocess.Popen([bin_ / "sniffdog.exe", "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL)
    try:
        ran = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(INSTALL_PS1)], env=env,
                             capture_output=True, text=True, timeout=120)
    finally:
        running.kill()
        running.wait()
    assert ran.returncode != 0 and "Sniffdog is running on this computer" in ran.stdout and "Nothing was changed" in ran.stdout, ran.stdout
    with pytest.raises(FileNotFoundError):
        asked()
