import json, subprocess, time


def out(*args, stdin=None, timeout=300):
    try:
        return subprocess.run(["kubectl", *args], input=stdin, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "timed out")


def kubectl(*args, **kw):
    r = out(*args, **kw)
    if r.returncode: raise RuntimeError(f"kubectl {' '.join(args)[:200]}: {r.stderr[-600:]}")
    return r.stdout


def ok(*args, **kw): return out(*args, **kw).returncode == 0


def apply(objects): return kubectl("apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}))


def pods(ns, selector): return json.loads(kubectl("-n", ns, "get", "pods", "-l", selector, "-o", "json"))["items"]


def node_names(): return kubectl("get", "nodes", "-o", "jsonpath={.items[*].metadata.name}").split()


def wait(fn, seconds, what, every=3):
    end = time.time() + seconds
    while time.time() < end:
        got = fn()
        if got: return got
        time.sleep(every)
    raise RuntimeError(f"not within {seconds}s: {what}")
