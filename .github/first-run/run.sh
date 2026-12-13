#!/usr/bin/env bash
# The first run, as a person does it, on the incident in incident.yaml. Two paths:
#   1. a person runs Sniffdog's own agent: doctor, investigate, approve, live-traffic test (needs a model key);
#   2. Claude Code (or any agent) proposes a config fix and Sniffdog tests it on a copy (no model key).
# Exits non-zero with one line saying which step failed. Writes its files to $OUT.
set -uo pipefail
OUT="${OUT:-first-run-out}"
mkdir -p "$OUT"
say() { printf '\n\033[1m$ %s\033[0m\n' "$*"; }
fail() { printf '\nFIRST RUN FAILED: %s\n' "$*" | tee -a "$OUT/failed.txt"; exit 1; }
miss() { printf '\nSTEP FAILED: %s\n' "$*" | tee -a "$OUT/failed.txt"; }  # record it, go on to the next path
idle() { printf '\n# %s\n' "$*"; }
# a few seconds on screen in the recording: the GIF cuts idle time, so keep emitting an invisible reset meanwhile
hold() { local n=$(( ${1:-4} * 2 )); while [ $n -gt 0 ]; do printf '\033[0m'; sleep 0.5; n=$((n - 1)); done; }

if [ "${FROM:-release}" = "release" ]; then
  say "curl -fsSL https://sniffdog.dev/install.sh | sh"
  curl -fsSL https://sniffdog.dev/install.sh | sh || fail "the installer failed"
  export PATH="$HOME/.local/bin:$HOME/.sniffdog/bin:$PATH"
fi
command -v sniffdog >/dev/null || fail "sniffdog is not on PATH after install"
sniffdog --version

say "sniffdog doctor"
sniffdog doctor || fail "the doctor found a problem"
hold 4

agent_path() {
  q="checkout in namespace shop sits at about 90% of its memory limit; find out why and propose a fix"
  say "sniffdog ask \"$q\""
  # what a person sees (kept in answer.txt for the ids): colours and the terminal's width survive the pipe
  FORCE_COLOR=1 COLUMNS="${COLUMNS:-$(tput cols 2>/dev/null || echo 110)}" sniffdog ask "$q" | tee "$OUT/answer.txt"
  code=${PIPESTATUS[0]}
  hold 8
  [ $code -eq 0 ] || { miss "sniffdog ask exited $code"; return; }
  sid=$(grep -oE 'sub_[0-9a-f]{12}' "$OUT/answer.txt" | tail -1)
  if [ -n "$sid" ]; then  # the agent proposed a config fix itself: the person tests it on a copy
    echo "$sid" > "$OUT/agent-submission-id.txt"
    idle "the agent proposed a config fix; the next step tests it on a copy taking live traffic (sped up)"
    say "sniffdog referee approve $sid"
    SNIFFDOG_UNATTENDED_APPROVE=1 sniffdog referee approve "$sid" | tee "$OUT/agent-referee.txt" \
      || { miss "the test of the agent's change $sid failed"; return; }
    hold 7
    return
  fi
  id=$(grep -oE 'fc_[0-9a-f]{12}' "$OUT/answer.txt" | tail -1)
  [ -n "$id" ] || id=$(sniffdog fixes --json | grep -oE 'fc_[0-9a-f]{12}' | head -1)
  [ -n "$id" ] || { miss "the agent proposed no fix (its answer is in answer.txt)"; return; }
  echo "$id" > "$OUT/fix-id.txt"

  idle "the next step runs a live-traffic test on copies of checkout (several minutes, sped up in the recording)"
  say "sniffdog review $id --approve --yes"
  SNIFFDOG_UNATTENDED_APPROVE=1 sniffdog review "$id" --approve --yes || { miss "the review of $id failed"; return; }
  sniffdog fix "$id" --json > "$OUT/fix.json" || { miss "sniffdog fix $id failed"; return; }
  sniffdog report "$id" -o "$OUT/report.html" || true
}
[ "${PATHS:-both}" != "referee" ] && agent_path

if [ "${PATHS:-both}" != "agent" ]; then
  cat > "$OUT/claude-fix.json" <<'JSON'
{"workload": {"namespace": "shop", "deployment": "checkout"},
 "change": [{"container": "app", "env": {"CACHE_MB": "64"}}],
 "claim": {"metric": "memory_usage", "direction": "down", "min_effect_pct": 30}}
JSON
  idle "Claude Code proposes a config fix (the cache is sized too large) and Sniffdog tests it on a copy"
  say "sniffdog referee connect claude"  # what installing the Claude Code plugin does once
  sniffdog referee connect claude --namespace shop > "$OUT/connect.txt" || fail "connecting Claude failed"
  head -5 "$OUT/connect.txt"  # connected, and the two lines that install the Claude Code plugin
  say "sniffdog referee submit claude-fix.json --agent claude"
  sniffdog referee submit "$OUT/claude-fix.json" --agent claude | tee "$OUT/submit.txt" || fail "the submission failed"
  sid=$(grep -oE 'sub_[0-9a-f]{12}' "$OUT/submit.txt" | head -1)
  [ -n "$sid" ] || fail "no submission id in the submit output"
  echo "$sid" > "$OUT/submission-id.txt"
  say "sniffdog referee approve $sid"
  SNIFFDOG_UNATTENDED_APPROVE=1 sniffdog referee approve "$sid" | tee "$OUT/referee.txt" || fail "the test of $sid failed"
  hold 7
fi

# The verdicts, for the job summary (into files, not the recording: the cards above already show them).
# The check passes only if a real fix was proven on live traffic.
proven=0
if [ -f "$OUT/fix.json" ]; then
  python3 - "$OUT/fix.json" > "$OUT/agent-verdict.txt" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
v = d.get("verdict") or {}
print(f"agent's fix {d.get('fix_class')}: {d.get('status')} — {v.get('sentence') or d.get('outcome') or ''}")
PY
  grep -q "Proven" "$OUT/agent-verdict.txt" && proven=1
fi
if [ -f "$OUT/agent-referee.txt" ]; then
  grep -iE "proven|not proven|worse|inconclusive" "$OUT/agent-referee.txt" | head -3 > "$OUT/agent-verdict.txt"
  grep -q "Proven" "$OUT/agent-verdict.txt" && proven=1
fi
if [ -f "$OUT/referee.txt" ]; then
  grep -iE "proven|not proven|worse|inconclusive" "$OUT/referee.txt" | head -3 > "$OUT/referee-verdict.txt"
  grep -q "^.*Proven" "$OUT/referee-verdict.txt" && proven=1
fi
[ $proven -eq 1 ] || fail "no fix was proven on live traffic (verdicts above)"
[ ! -s "$OUT/failed.txt" ] || fail "a fix was proven, but a step failed (above)"
echo "FIRST RUN PASSED" > "$OUT/result.txt"
