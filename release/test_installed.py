"""Run the unit tests against an installed, compiled Sniffdog instead of the source tree.

    <installed python> release/test_installed.py

The tests are copied to a temporary directory, with everything else in the repository but the product's
own source: so only the compiled modules can be imported, and the tests that compare the README, the docs
and the plugin with the program compare them with the compiled one. Tests for code that isn't part of the
product build (the legacy backend, model training, the release tooling itself, live clusters, Postgres)
are left out, and the few that need the source; the rest must pass.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NOT_IN_BUILD = [
    "test_release_wheel.py", "test_installer_signing.py",  # the release tooling and installers, not shipped
    "test_autonomous_sre.py", "test_sandbox_honesty.py", "test_mcp_server.py",  # legacy backend modules
    "test_bloodhound_data.py", "test_bloodhound_flywheel.py", "test_decider.py",  # model training tooling
    "test_postgres_parity.py", "test_live_autoheal.py", "test_live_kubernetes_events.py",  # need services
]
SOURCE = ("backend/", "sniffdog/")
NEEDS_SOURCE = [
    # these read the program's own text
    "test_cases.py::test_agents_are_asked_for_words_that_exist",
    "test_docs_name_real_things.py::test_every_variable_is_one_the_program_reads",
    "test_docs_name_real_things.py::test_every_file_the_texts_point_to_is_there",
    "test_docs_name_real_things.py::test_the_ready_role_covers_every_reading_call",
    "test_docs_name_real_things.py::test_the_permissions_tables_say_what_a_test_does",
    "test_docs_name_real_things.py::test_messages_the_help_pages_quote_are_the_program_s_own",
    "test_docs_name_real_things.py::test_files_on_the_person_s_machine_have_these_names",
    "test_plugin_texts.py::test_every_name_in_a_skill_is_a_tool_an_input_or_a_field",
    # and these pretend to be on another system, or replace a built-in: a compiled module has settled both
    "test_home_folder.py::test_what_linux_says_about_its_disks",
    "test_updates.py::test_the_line_has_the_command_for_this_install_and_never_the_servers",
]


def main() -> int:
    import sniffdog

    where = Path(sniffdog.__file__).parent
    if (where / "cli.py").exists():
        print(f"sniffdog at {where} is a source install, not the compiled build", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        files = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout.decode()
        for name in filter(None, files.split("\0")):
            if not name.startswith(SOURCE):
                (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, Path(tmp) / name)
        cmd = [sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider",
               *[f"--ignore=tests/{name}" for name in NOT_IN_BUILD], *[f"--deselect=tests/{name}" for name in NEEDS_SOURCE]]
        return subprocess.run(cmd, cwd=tmp).returncode


if __name__ == "__main__":
    raise SystemExit(main())
