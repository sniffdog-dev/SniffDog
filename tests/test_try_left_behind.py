"""A terminal that died in the middle of `sniffdog try`: the next look has to notice, and may not fall over itself."""

import subprocess
import sys

from sniffdog import try_cli


def test_a_terminal_that_is_gone_is_told_from_one_that_still_waits():
    here = try_cli._this_terminal()
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert not try_cli._terminal_gone({"terminal": here, "waiter": here, **here})
    gone = {**here, "pid": child.pid}
    assert try_cli._terminal_gone({"terminal": gone, "waiter": gone, **gone})
    other = {**gone, "host": "another computer"}
    assert not try_cli._terminal_gone({"terminal": other, "waiter": other, **other})  # nobody can tell from here
