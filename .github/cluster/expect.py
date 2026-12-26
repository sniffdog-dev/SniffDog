"""expect.py report.json [namespace/name ...]: every name is in a finding; without names, nothing is broken."""
import json
import sys

report, wanted = json.load(open(sys.argv[1])), sys.argv[2:]
failed = [n for n in report["not_checked"] if "the check failed" in n["why"]]
bad = [f for f in report["findings"] if f["severity"] != "notice"]
said = " ".join(f["ref"].replace("/deployment/", "/").replace("/service/", "/") + " " + f["title"] + " " + json.dumps(f["also"]) for f in bad)
print(len(bad), "findings,", sum(report["checked"].values()), "checks made")
for f in bad:
    print(" ", f["severity"], f["ref"], "|", f["title"])
missing = [w for w in wanted if w not in said]
if failed or missing or (not wanted and bad) or sum(report["checked"].values()) < 20:
    sys.exit(f"failed checks: {failed}; not found: {missing}")
