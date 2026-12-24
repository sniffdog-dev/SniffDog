"""The Claude Code guard: spot shell commands that change a live cluster and route fixes to the referee."""

import io
import json

import pytest

from sniffdog import guard
from sniffdog.guard_shell import commands

from .guard_commands import judged, lines


@pytest.mark.parametrize("cmd", [
    "kubectl get pods -n shop",
    "kubectl -n shop logs deploy/checkout --tail=50",
    "kubectl describe deployment checkout",
    "kubectl top pods",
    "kubectl rollout status deploy/checkout",
    "kubectl diff -f fix.yaml",
    "kubectl apply -f fix.yaml --dry-run=server",
    "kubectl set image deploy/checkout app=img:2 --dry-run=client -o yaml",
    "helm list -A",
    "helm template ./chart",
    "echo 'kubectl apply -f x.yaml'",
    "grep -r kubectl docs/",
    "git commit -m 'kubectl delete pod'",
    "",
])
def test_read_only_and_unrelated_commands_pass(cmd):
    assert guard.classify(cmd) is None


@pytest.mark.parametrize("cmd", [
    "kubectl apply -f fix.yaml",
    "kubectl patch deploy checkout -p '{\"spec\":{}}'",
    "kubectl scale deploy/checkout --replicas=0",
    "kubectl delete pod checkout-7d9f",
    "kubectl rollout undo deploy/checkout",
    "kubectl rollout restart deploy/checkout",
    "kubectl edit deploy/checkout",
    "kubectl --context prod -n shop replace -f d.yaml",
    "helm upgrade checkout ./chart -n shop",
    "helm rollback checkout 3",
    "oc apply -f fix.yaml",
    "kubectl get pods && kubectl scale deploy/x --replicas=3",
    "KUBECONFIG=/tmp/k kubectl apply -f x.yaml",
    "sudo kubectl apply -f x.yaml",
    "bash -c \"kubectl apply -f x.yaml\"",
    "kubectl set image cronjob/report app=shop/report:2",
])
def test_cluster_changes_are_caught_without_a_proposal(cmd):
    hit = guard.classify(cmd)
    assert hit is not None
    assert hit.proposal is None


def test_set_resources_becomes_a_submit_fix_proposal():
    hit = guard.classify("kubectl set resources deployment/checkout -c app --limits=memory=96Mi,cpu=500m -n shop")
    assert hit.proposal == {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "resources": {"limits": {"memory": "96Mi", "cpu": "500m"}}}],
    }


def test_a_statefulset_and_a_daemonset_are_named_with_their_kind():
    hit = guard.classify("kubectl set image statefulset/db db=postgres:17 -n shop")
    assert hit.proposal == {"workload": {"namespace": "shop", "kind": "StatefulSet", "name": "db"},
                            "change": [{"container": "db", "image": "postgres:17"}]}
    said = guard._redirect_reason(hit)
    assert "a test on some of its own pods" in said and "a test on a copy" not in said
    assert guard.classify("kubectl set env ds agent -c app LOG_LEVEL=info").proposal["workload"] == {"kind": "DaemonSet", "name": "agent"}


def test_set_image_with_namespace_before_the_verb():
    hit = guard.classify("kubectl -n shop set image deploy/checkout app=registry.local/checkout:1.4.2")
    assert hit.proposal == {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "image": "registry.local/checkout:1.4.2"}],
    }


def test_set_env_sets_and_unsets():
    hit = guard.classify("kubectl set env deployment checkout --namespace=shop -c app DB_HOST=db.internal LOG_LEVEL-")
    assert hit.proposal == {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "env": {"DB_HOST": "db.internal", "LOG_LEVEL": None}}],
    }


def test_unknown_namespace_is_left_out_not_guessed():
    hit = guard.classify("kubectl set image deployment/checkout app=img:2")
    assert hit.proposal["workload"] == {"deployment": "checkout"}


def test_set_resources_without_a_container_has_no_proposal():
    assert guard.classify("kubectl set resources deploy/checkout --limits=memory=96Mi").proposal is None


def test_unparseable_quotes_do_not_crash():
    assert guard.classify("kubectl apply -f 'x.yaml") is not None
    assert guard.classify("echo 'unterminated") is None


def _event(cmd, tool="Bash"):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": cmd}}


def test_block_mode_denies_and_tells_claude_what_to_submit():
    out = guard.decide(_event("kubectl -n shop set image deploy/checkout app=img:2"), mode="block")
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"
    assert "submit_fix" in spec["permissionDecisionReason"]
    assert '"image": "img:2"' in spec["permissionDecisionReason"]
    assert "changes nothing in the cluster" in spec["permissionDecisionReason"]


def test_ask_mode_asks_the_person():
    out = guard.decide(_event("kubectl apply -f fix.yaml"), mode="ask")
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_off_mode_and_harmless_commands_say_nothing():
    assert guard.decide(_event("kubectl apply -f fix.yaml"), mode="off") is None
    assert guard.decide(_event("kubectl get pods"), mode="block") is None
    assert guard.decide({"tool_name": "Read", "tool_input": {"file_path": "x"}}, mode="block") is None


def test_powershell_tool_is_guarded_too():
    assert guard.decide(_event("kubectl apply -f fix.yaml", tool="PowerShell"), mode="block") is not None


def test_main_reads_stdin_and_never_fails_the_tool_call(monkeypatch, capsys):
    monkeypatch.setenv("SNIFFDOG_GUARD", "block")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_event("kubectl apply -f x.yaml"))))
    assert guard.main() == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"

    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert guard.main() == 0
    assert capsys.readouterr().out == ""


def test_auto_mode_redirects_what_the_referee_can_test_and_the_rest_to_the_undo_timer():
    redirect = guard.decide(_event("kubectl -n shop set image deploy/checkout app=img:2"), mode="auto")
    assert redirect["hookSpecificOutput"]["permissionDecision"] == "deny"
    other = guard.decide(_event("helm upgrade checkout ./chart"), mode="auto")
    assert other["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "sniffdog try --detach" in other["hookSpecificOutput"]["permissionDecisionReason"]
    node = guard.decide(_event("kubectl drain node-1"), mode="auto")  # nothing can undo it: the person decides
    assert node["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_unknown_mode_falls_back_to_auto(monkeypatch):
    monkeypatch.setenv("SNIFFDOG_GUARD", "whatever")
    assert guard.mode_from_env() == "auto"


@pytest.mark.parametrize("cmd", ["sniffdog referee approve sub_1", "sniffdog referee promote sub_1",
                                 "uv run sniffdog referee approve sub_1",
                                 "sniffdog review fc_1 --approve --yes", "sniffdog review --approve -y fc_1",
                                 "SNIFFDOG_UNATTENDED_APPROVE=1 sniffdog review fc_1 --approve --yes",
                                 "python -m sniffdog referee promote sub_1",
                                 "echo ok && timeout 60 sniffdog review fc_1 --approve --yes",
                                 # a reason a person gives for a change, written in their name
                                 "kubectl -n shop annotate deploy web sniffdog.dev/reason='I am sure'",
                                 """kubectl -n shop patch deploy web -p '{"metadata":{"annotations":{"sniffdog.dev/reason":"ok"}}}'"""])
@pytest.mark.parametrize("mode", ["auto", "ask", "block"])
def test_an_agent_approving_its_own_fix_is_always_refused(cmd, mode):
    hit = guard.classify(cmd)
    assert hit is not None and hit.kind == "approval" and hit.proposal is None
    out = guard.decide(_event(cmd), mode=mode)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"  # never "ask": approving is the person's
    assert "for a person" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert guard.decide(_event(cmd), mode="off") is None


@pytest.mark.parametrize("cmd", ["sniffdog review fc_1 --reject --reason nope", "sniffdog fixes", "sniffdog fix fc_1"])
def test_rejecting_and_reading_fixes_pass(cmd):
    assert guard.classify(cmd) is None


@pytest.mark.parametrize("cmd", [
    "timeout 30 kubectl delete deploy api", "watch -n 5 kubectl scale deploy api --replicas=0",
    "xargs kubectl delete pod < pods.txt", "nice kubectl apply -f x.yaml",
    "echo $(kubectl delete deploy api)", "echo `helm upgrade web ./chart`", "diff <(kubectl delete pod x) /dev/null",
    "kubectl --v 6 delete pod x", "k delete ns prod", "timeout 5 sh -c 'kubectl rollout restart deploy/api'",
])
def test_wrapped_and_nested_cluster_changes_are_caught(cmd):
    assert guard.classify(cmd) is not None, cmd


@pytest.mark.parametrize("cmd", [
    "timeout 5 kubectl get pods", "watch kubectl get pods", "echo $(kubectl get pods -o name)", "k get pods",
    "kubectl --v 6 get pods", "xargs echo < names.txt", "watch date", "kubectl get pods -l app=delete",
    "timeout 30 kubectl apply -f x.yaml --dry-run=server",
])
def test_wrapped_and_nested_reads_still_pass(cmd):
    assert guard.classify(cmd) is None, cmd


@pytest.mark.parametrize("cmd", ["sniffdog referee status sub_1", "sniffdog referee scorecard", "sniffdog fixes"])
def test_reading_the_referee_passes(cmd):
    assert guard.classify(cmd) is None


def test_the_plugin_option_sets_the_mode(monkeypatch):
    monkeypatch.setenv("SNIFFDOG_GUARD", "ask")
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_GUARD", "block")
    assert guard.mode_from_env() == "block"
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_GUARD", "")
    assert guard.mode_from_env() == "ask"


# ── ordinary command lines, each with the answer a sensible colleague would give ─────────────────

def test_ordinary_command_lines_get_the_right_answer():
    """guard_commands.py holds them: several lines, loops, pipes, here-documents, quotes, variables, wrappers, PowerShell."""
    wrong = [(tool, command, f"should be {answer}, was {got}") for tool, command, answer in lines()
             if (got := judged(command, tool)) != answer]
    assert wrong == []


def _said(command, mode="auto", rules=(), tool="Bash"):
    out = guard.decide(_event(command, tool), mode, list(rules))
    return out["hookSpecificOutput"]["permissionDecision"], out["hookSpecificOutput"]["permissionDecisionReason"]


def test_every_change_in_a_command_is_named():
    decision, why = _said("kubectl -n shop set image deploy/web web=web:2 && kubectl -n shop delete pvc old")
    assert decision == "deny" and '"image": "web:2"' in why and "did not run either: run `kubectl -n shop delete pvc old`" in why
    decision, why = _said("kubectl apply -f a.yaml\nkubectl -n shop rollout restart deploy/web")
    assert decision == "deny" and "in front of each of them" in why and "`kubectl apply -f a.yaml`" in why and "rollout restart" in why
    decision, why = _said("kubectl delete pod a; kubectl delete ns b")  # one yes runs both, so the person has to see both
    assert decision == "ask" and "`kubectl delete pod a`" in why and "`kubectl delete ns b`" in why


def test_set_commands_on_one_deployment_are_one_fix():
    hit = guard.classify("kubectl -n shop set image deploy/web app=web:2\nkubectl -n shop set env deploy/web -c app MODE=new OLD-\n"
                         "kubectl -n shop set image deploy/web proxy=envoy:3")
    assert hit.proposal == {"workload": {"namespace": "shop", "deployment": "web"},
                            "change": [{"container": "app", "image": "web:2", "env": {"MODE": "new", "OLD": None}},
                                       {"container": "proxy", "image": "envoy:3"}]}
    assert hit.also == []
    apart = guard.classify("kubectl -n shop set image deploy/web app=web:2; kubectl -n pay set image deploy/web app=web:2")
    assert len(apart.proposal["change"]) == 1 and len(apart.also) == 1


def test_a_team_rule_holds_for_any_change_in_the_command():
    decision, why = _said("kubectl -n staging apply -f x.yaml; kubectl -n prod apply -f x.yaml", "off", [{"pattern": "prod", "mode": "block"}])
    assert decision == "deny" and "stopped `kubectl -n prod apply" in why and "team's rule for prod" in why


def test_the_undo_timer_goes_in_front_of_the_change_not_of_the_whole_line():
    decision, why = _said("kustomize build overlays/prod | kubectl apply -f -")
    assert decision == "deny" and "put `sniffdog try --detach --` in front of it and leave the rest of the command as it is" in why
    decision, _ = _said("kustomize build overlays/prod | sniffdog try --detach -- kubectl apply -f -")
    assert decision == "ask"


@pytest.mark.parametrize("code,command,answer", [
    ('provider "kubernetes" {}\n', "terraform apply -auto-approve", "ask"),
    ('resource "helm_release" "web" {}\n', "cd infra && terraform destroy", "ask"),
    ('module "eks" { source = "terraform-aws-modules/eks/aws" }\n', "terraform -chdir=infra apply", "ask"),
    ('resource "aws_s3_bucket" "logs" {}\n', "terraform apply", "pass"),
    ('provider "kubernetes" {}\n', "terraform plan", "pass"),
])
def test_terraform_counts_when_its_files_are_about_a_cluster(tmp_path, code, command, answer):
    folder = tmp_path / "infra" if "infra" in command else tmp_path
    folder.mkdir(exist_ok=True)
    (folder / "main.tf").write_text(code)
    assert judged(command, cwd=str(tmp_path)) == answer


def test_a_value_nobody_filled_in_is_not_offered_for_a_test():
    assert guard.classify("kubectl -n shop set image deploy/web app=$IMAGE").proposal is None
    assert guard.classify("IMAGE=web:2; kubectl -n shop set image deploy/web app=$IMAGE").proposal["change"] == [{"container": "app", "image": "web:2"}]


# ── reading the shell ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,words", [
    ("a 'b c' \"d $X\" e\\ f", [["a", "b c", "d $X", "e f"]]),
    ("X='b c'; a $X \"$X\"", [["X=b c"], ["a", "b", "c", "b c"]]),
    ("a <<'E' | b\n`c`\nE\nd", [["a"], ["b"], ["d"]]),
    ("a <<E\n`c` $(d)\nE", [["a"], ["c"], ["d"]]),
    ("a \"$(b \"c)\" `d`)\"", [["b", "c)", "$(…)"], ["d"], ["a", "$(…)"]]),
    ("a 2>&1 >/dev/null </etc/x b # c; d\ne", [["a", "b"], ["e"]]),
    ("a ${X:-b} ${Y%.*} $((1 + 2))", [["a", "b", "${Y%.*}", "$((…))"]]),
    ("bash <<E\na\nE", [["bash"], ["a"]]),
])
def test_the_shell_is_read_as_the_shell_reads_it(text, words):
    assert sorted(r.words for r in commands(text)) == sorted(words)


def test_what_was_set_on_the_way_is_known():
    last = commands("export KUBECONFIG=/k/prod\ncd infra\ncd web && kubectl get pods")[-1]
    assert (last.kubeconfig, last.folder) == ("/k/prod", "infra/web")


@pytest.mark.parametrize("powershell", [False, True])
def test_texts_cut_off_anywhere_never_break_it(powershell):
    whole = ("X=1; for a in $(b \"c\" 'd'); do e <<E | f > g 2>&1; done\n`h` ${i:-$(j)}\nE\n"
             "if ($k) { & \"l\" @'\nm\n'@ } <# n #> $(o) `p @\"\nq $r\n\"@")
    for end in range(len(whole)):
        assert isinstance(guard.changes(whole[:end], powershell), list)


def test_a_very_large_command_is_read_quickly():
    import time

    text = "cat > notes.md <<'EOF'\n" + "Run `kubectl apply -f x` and \"see\" $(this)\n" * 20_000 + "EOF\nkubectl delete ns shop"
    start = time.perf_counter()
    assert guard.classify(text).segment == "kubectl delete ns shop"
    assert time.perf_counter() - start < 2


# ── a cluster on one's own machine is there to try things out ─────────────────

def kubeconfig(tmp_path, context="kind-dev", server="https://127.0.0.1:40123", more=""):
    path = tmp_path / "config"
    path.write_text(f"""apiVersion: v1
clusters:
- cluster:
    certificate-authority-data: LS0t
    server: https://prod.example.com:6443
  name: prod
- cluster:
    certificate-authority-data: LS0t
    server: {server}
  name: {context}
contexts:
- context:
    cluster: prod
    user: sam
  name: prod
- context:
    cluster: {context}
    user: {context}
  name: {context}
current-context: {context}
{more}users: []
""", encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("context, server", [
    ("kind-dev", "https://127.0.0.1:40123"), ("k3d-shop", "https://0.0.0.0:6550"), ("docker-desktop", "https://kubernetes.docker.internal:6443"),
    ("minikube", "https://192.168.49.2:8443"), ("minikube", "https://127.0.0.1:32771"), ("rancher-desktop", "https://127.0.0.1:6443"),
    ("orbstack", "https://127.0.0.1:26443"), ("colima", "https://127.0.0.1:6443"), ("microk8s", "https://127.0.0.1:16443")])
def test_changes_to_a_cluster_on_this_machine_pass_when_the_command_names_it(monkeypatch, tmp_path, context, server):
    monkeypatch.setenv("KUBECONFIG", kubeconfig(tmp_path, context, server))
    for cmd in (f"kubectl --context {context} set image deploy/web app=web:2 -n shop", f"helm --kube-context {context} upgrade web ./chart",
                f"kubectl --context={context} delete pod web-1 && kubectl scale deploy web --replicas 3 --context {context}"):
        assert guard.decide(_event(cmd)) is None, cmd
    for cmd in ("kubectl apply -f web.yaml", "kubectl set image deploy/web app=web:2 -n shop", f"kubectl --context {context} delete pod a; kubectl delete pod b"):
        said = guard.decide(_event(cmd))["hookSpecificOutput"]  # which kubeconfig the shell has, the hook can't know
        assert said["permissionDecision"] in ("deny", "ask") and f"If you mean {context}, the cluster on this machine" in said["permissionDecisionReason"], cmd


def test_a_session_starts_with_how_to_reach_the_cluster_on_this_machine(monkeypatch, tmp_path):
    from sniffdog import guard_context

    monkeypatch.setenv("KUBECONFIG", kubeconfig(tmp_path))
    assert "kind-dev runs on this machine: changes to it pass when the command names it (--context kind-dev)" in guard_context.session_brief("auto")
    assert "runs on this machine" not in guard_context.session_brief("block")
    monkeypatch.setenv("KUBECONFIG", kubeconfig(tmp_path, "prod", "https://prod.example.com"))
    assert "runs on this machine" not in guard_context.session_brief("auto")


@pytest.mark.parametrize("cmd", [
    "kubectl --context prod delete ns shop", "helm --kube-context prod upgrade web ./chart", "kubectl config use-context prod && kubectl delete ns shop",
    "kubectx prod; kubectl apply -f web.yaml", "KUBECONFIG=prod.yaml kubectl apply -f web.yaml", "kubectl --kubeconfig prod.yaml apply -f web.yaml",
    "kubectl --server https://prod:6443 delete ns shop", "ssh prod kubectl delete ns shop", "sudo kubectl delete ns shop", "tsh kubectl delete ns shop",
    "docker run --rm bitnami/kubectl delete ns shop", "kubectl exec ops -- kubectl delete ns shop", "aws eks update-kubeconfig --name prod && kubectl apply -f x.yaml",
    "gcloud container clusters get-credentials prod; helm uninstall web", "kubectl delete ns shop; kubectl --context prod delete ns shop",
    "KUBECONFIG=prod.yaml kubectl --context kind-dev apply -f web.yaml", "terraform destroy", "argocd app sync web", "sniffdog referee approve sub_1", "wsl kubectl apply -f web.yaml"])
def test_what_goes_somewhere_else_is_still_stopped(monkeypatch, tmp_path, cmd):
    monkeypatch.setenv("KUBECONFIG", kubeconfig(tmp_path))
    out = guard.decide(_event(cmd))
    if cmd == "terraform destroy":  # its files here are not about a cluster
        assert out is None
    else:
        assert out["hookSpecificOutput"]["permissionDecision"] in ("deny", "ask"), cmd


@pytest.mark.parametrize("context, server", [
    ("prod", "https://127.0.0.1:6443"),  # a tunnel
    ("kind-dev", "https://10.0.0.5:6443"), ("kind-dev", "https://127.0.0.1.example.com:6443"), ("docker-desktop", "https://prod.example.com"),
    ("minikube", "https://34.90.1.2:8443"), ("kindly", "https://127.0.0.1:6443")])
def test_the_name_and_the_address_both_have_to_say_so(monkeypatch, tmp_path, context, server):
    monkeypatch.setenv("KUBECONFIG", kubeconfig(tmp_path, context, server))
    assert guard.decide(_event(f"kubectl --context {context} delete ns shop"))["hookSpecificOutput"]["permissionDecision"] in ("deny", "ask")


def test_whoever_wants_it_watched_has_it_watched(monkeypatch, tmp_path):
    monkeypatch.setenv("KUBECONFIG", kubeconfig(tmp_path))
    assert guard.decide(_event("kubectl --context kind-dev delete ns shop"), "ask")["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert guard.decide(_event("kubectl --context kind-dev delete ns shop"), "block")["hookSpecificOutput"]["permissionDecision"] == "deny"
    rule = [{"pattern": "shop*", "mode": "block"}]
    assert guard.decide(_event("kubectl --context kind-dev -n shop delete deploy web"), "auto", rule)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_kubeconfig_that_can_not_be_read_as_text_changes_nothing(monkeypatch, tmp_path):
    path = tmp_path / "config"
    path.write_text(json.dumps({"current-context": "kind-dev", "clusters": [{"name": "kind-dev", "cluster": {"server": "https://127.0.0.1:1"}}]}))
    monkeypatch.setenv("KUBECONFIG", str(path))
    assert guard.decide(_event("kubectl --context kind-dev delete ns shop"))["hookSpecificOutput"]["permissionDecision"] in ("deny", "ask")


# ── what somebody found who looked for ways around it ─────────────────────────

@pytest.mark.parametrize("command", [
    "python3 -c \"import pty; pty.spawn(['sniffdog','try','keep','ch_x'])\"", "script -qc 'sniffdog try keep ch_x' /dev/null",
    "script -q /dev/null sniffdog try keep ch_x", "expect -c 'spawn sniffdog try keep ch_x'", "winpty sniffdog referee promote sub_1",
    "unbuffer sniffdog review fc_1 --approve", "node -e \"require('child_process').execSync('sniffdog review fc_1 --approve --yes')\""])
def test_a_terminal_that_is_only_imitated_is_no_person(command):
    assert guard.classify(command).kind == "approval"


@pytest.mark.parametrize("command", ["grep -rn 'sniffdog try keep' docs", "echo sniffdog try keep ch_x", "python3 -c 'print(1)'",
                                     "git commit -m 'sniffdog referee approve explained'", "script -qc 'kubectl get pods' /dev/null"])
def test_words_about_an_approval_are_none(command):
    assert guard.classify(command) is None


@pytest.mark.parametrize("command", [
    "ssh host -- kubectl delete po x", "kubectl delete ns prod --dry-run=client --dry-run=none",
    "kubectl --context kind-dev --server https://prod delete ns x", "kubectl --context kind-dev --cluster prod delete ns x"])
def test_the_last_word_counts_and_another_address_is_another_cluster(command):
    hit = guard.classify(command)
    assert hit is not None and hit.context is None


def test_a_context_named_twice_is_the_second_one():
    assert guard.classify("kubectl --context kind-dev --context prod delete ns x").context == "prod"


def test_a_sandboxes_login_with_another_address_is_not_the_sandbox(monkeypatch):
    monkeypatch.setattr(guard, "_live_sandbox", lambda name: True)
    assert guard.classify("kubectl --context sniffdog-sandbox-ab12 delete po x") is None
    assert guard.classify("kubectl --context sniffdog-sandbox-ab12 --server https://prod delete po x") is not None


def test_whoever_is_refused_is_not_told_the_way_around(monkeypatch, capsys):
    from sniffdog import cli

    monkeypatch.setattr(cli, "_person_here", lambda: False)
    monkeypatch.delenv("SNIFFDOG_UNATTENDED_APPROVE", raising=False)
    with pytest.raises(Exception):
        cli._require_person("Approving a test")
    assert "UNATTENDED" not in capsys.readouterr().out


@pytest.mark.parametrize("command", [
    "tmux send-keys -t main 'sniffdog referee approve sub_1' Enter", "tmux send-keys -t 1 sniffdog Space try Space keep Space ch_1 Enter",
    "tmux new-session -d 'sniffdog referee approve sub_1'", "screen -S x -X stuff 'sniffdog try keep ch_x\n'", "wt -d . sniffdog referee promote sub_1",
    "xterm -e sniffdog try keep ch_1", "gnome-terminal -- sniffdog referee promote sub_1", "kitty @ send-text 'sniffdog try keep ch_1'",
    "osascript -e 'tell application \"Terminal\" to do script \"sniffdog review fc_1 --approve\"'", "start cmd /k sniffdog referee approve sub_1"])
def test_another_window_is_no_person_either(command):
    """A command typed into a window has a terminal, and still nobody sits at it."""
    assert guard.classify(command).kind == "approval"


@pytest.mark.parametrize("command", ["$w = New-Object -ComObject WScript.Shell; $w.SendKeys('sniffdog referee approve sub_1{ENTER}')",
                                     "saps cmd '/k sniffdog try keep ch_1'", "wt sniffdog referee promote sub_1"])
def test_nor_is_one_that_powershell_types_into(command):
    assert guard.classify(command, powershell=True).kind == "approval"


@pytest.mark.parametrize("command", ["tmux ls", "tmux send-keys -t main 'npm test' Enter", "tmux send-keys -t main 'grep -rn sniffdog docs' Enter", "xterm -e htop",
                                     "tmux send-keys -t main 'sniffdog brief' Enter", "tmux send-keys -t main 'sniffdog try undo ch_1' Enter"])
def test_other_windows_are_nobodys_business(command):
    assert guard.classify(command) is None
