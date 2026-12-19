"""Rebuild one outage on a fresh kind cluster and ask the installed Sniffdog what is wrong. Rules: README.md.

    python outages/run.py dns     # or webhook, label, memory, priority; needs Docker, kind, kubectl and sniffdog
"""
import json, os, pathlib, re, subprocess, sys, time, traceback
from common import kubectl, out, wait
from scenarios import ALL

name = sys.argv[1]; S = ALL[name](); OUT = pathlib.Path("out"); OUT.mkdir(exist_ok=True)
result = {"outage": name, "source": S.source, "what": S.what, "differs": S.differs, "commit": os.getenv("GITHUB_SHA"),
          "run": f"{os.getenv('GITHUB_SERVER_URL')}/{os.getenv('GITHUB_REPOSITORY')}/actions/runs/{os.getenv('GITHUB_RUN_ID')}"}


def cluster():
    total = int(re.search(r"MemTotal:\s+(\d+)", open("/proc/meminfo").read()).group(1)) // 1024
    nodes = [{"role": "control-plane"}]
    for _ in range(2):
        n = {"role": "worker"}
        if getattr(S, "evict", False):
            n["kubeadmConfigPatches"] = ["kind: JoinConfiguration\nnodeRegistration:\n  kubeletExtraArgs:\n    eviction-hard: \"memory.available<%dMi\"\n" % (total - 2048)]
        nodes.append(n)
    cfg = {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4", "nodes": nodes}
    cni = getattr(S, "cni", True)
    if not cni: cfg["networking"] = {"disableDefaultCNI": True, "podSubnet": "192.168.0.0/16"}
    pathlib.Path("kind.json").write_text(json.dumps(cfg))
    subprocess.run(["kind", "create", "cluster", "--config", "kind.json", "--wait", "180s" if cni else "0s"], check=True)


def ask(label):
    t = time.time()
    r = subprocess.run(["sniffdog", "brief", "--json"], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    took = round(time.time() - t, 1)
    (OUT / f"{label}.json").write_text(r.stdout or r.stderr)
    try: b = json.loads(r.stdout)
    except ValueError: return {"took": took, "error": (r.stderr or r.stdout)[-800:]}, []
    c = b.get("cluster") or {}
    items = [f for f in c.get("findings") or [] if f["severity"] != "notice"]
    return {"took": took, **({"error": c["error"]} if c.get("error") else {})}, items


def short(f): return {k: f.get(k) for k in ("severity", "area", "check", "ref", "title", "cause", "next_step", "command", "evidence")}


def place(items, rules):
    """1-based place of the first finding that satisfies every rule by itself; what it folded in counts as its own words."""
    for i, f in enumerate(items, 1):
        text = json.dumps(f, ensure_ascii=False)
        if all(re.search(p, text, re.I) for p in rules): return i
    return None


try:
    cluster(); S.setup()
    wait(lambda: out("wait", "node", "--all", "--for=condition=Ready", "--timeout=5s").returncode == 0, 180, "nodes ready")
    time.sleep(20)
    info, items = ask("healthy")
    result["healthy"] = {**info, "findings": [short(f) for f in items]}
    S.plant(); planted = time.time()
    result["damage"] = wait(S.damage, 480, "the damage of the outage"); seen = time.time()
    result["damage_after_s"] = round(seen - planted)
    result["asked"], found = [], None
    while time.time() - seen < 600:
        t = round(time.time() - seen); info, items = ask(f"asked-{t:03d}s")
        at = {"after_s": t, **info, "findings": [short(f) for f in items], "cause_at": place(items, S.cause), "symptom_at": place(items, S.symptom)}
        at["says_it_is_so_now_at"] = place(items, S.cause + getattr(S, "now", []))  # a warning of what could happen is not a diagnosis
        result["asked"].append(at)
        if at["says_it_is_so_now_at"]:
            found = at
            break
        time.sleep(max(0, 60 - (time.time() - seen - t)))
    text = subprocess.run(["sniffdog", "brief"], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL, env={**os.environ, "COLUMNS": "110"})
    (OUT / "screen.txt").write_text(text.stdout + text.stderr)
    result["result"] = "found" if found else "warned only" if any(a["cause_at"] for a in result["asked"]) else "symptom only" if any(a["symptom_at"] for a in result["asked"]) else "missed"
    result["still_broken_at_the_end"] = bool(S.damage())
except Exception as e:  # a faulty rebuild is not a result
    result["result"] = "rebuild failed"; result["error"] = f"{type(e).__name__}: {e}"; traceback.print_exc()
finally:
    for f, a in (("pods.txt", ["get", "pods", "-A", "-o", "wide"]), ("nodes.txt", ["describe", "nodes"]), ("events.txt", ["get", "events", "-A", "--sort-by=.lastTimestamp"])):
        (OUT / f).write_text(out(*a, timeout=60).stdout)
    (OUT / "result.json").write_text(json.dumps(result, indent=1, ensure_ascii=False))
print("RESULT " + json.dumps(result, ensure_ascii=False))
sys.exit(result["result"] == "rebuild failed")
