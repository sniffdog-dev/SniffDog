"""No value that somebody typed into a command is ever shown or kept: not on the screen, in the record, the journal, an annotation, in
Slack or with the team."""

import pytest

from backend.harness.undo import mask_command

K = "kubectl"
ENV = '{"spec":{"template":{"spec":{"containers":[{"name":"app","image":"web:2","env":[{"name":"DB_PASSWORD","value":"hunter2"}]}]}}}}'

SECRET = [
    [K, "-n", "shop", "patch", "deploy", "web", "-p", ENV],
    [K, "patch", "deploy", "web", f"--patch={ENV}"],
    [K, "patch", "deploy", "web", "--patch", ENV],
    [K, "patch", "deploy", "web", f"-p{ENV}"],
    [K, "patch", "cm", "cfg", "-p", '{"data":{"url":"postgres://u:hunter2@db"}}'],
    [K, "patch", "cm", "cfg", "--type=json", "-p", '[{"op":"replace","path":"/data/MODE","value":"hunter2"}]'],
    [K, "patch", "cm", "cfg", "-p", "data:\n  MODE: hunter2\n"],
    [K, "patch", "cm", "cfg", "-p", '{"data":{"name":"hunter2","image":"hunter2"}}'],
    [K, "patch", "deploy", "web", "--type=json", "-p",
     '[{"op":"add","path":"/spec/template/spec/containers/0/env/-","value":{"name":"PIN","value":"hunter2"}}]'],
    [K, "patch", "deploy", "web", "-p", '{"metadata":{"annotations":{"note":"hunter2"}}}'],
    [K, "patch", "deploy", "web", "-p", '{"spec":{"template":{"spec":{"containers":[{"name":"a","args":["--pin","hunter2"]}]}}}}'],
    [K, "patch", "deploy", "web", "-p", "{not json: hunter2"],
    [K, "run", "x", "--image=y", '--overrides={"spec":{"containers":[{"env":[{"name":"A","value":"hunter2"}]}]}}'],
    [K, "create", "secret", "docker-registry", "r", "--docker-password=hunter2"],
    [K, "create", "secret", "docker-registry", "r", "--docker-password", "hunter2", "--docker-username", "bob"],
    [K, "--token=hunter2", "scale", "deploy/x", "--replicas=3"],
    [K, "--token", "hunter2", "scale", "deploy/x", "--replicas=3"],
    ["helm", "upgrade", "x", "chart", "--set", "db.pin=hunter2"],
    ["helm", "upgrade", "x", "chart", "--set", "a=1,db.password=hunter2"],
    ["helm", "upgrade", "x", "chart", "--set", "env[0].value=hunter2"],
    ["helm", "upgrade", "x", "chart", "--set=env[0].value=hunter2"],
    ["helm", "upgrade", "x", "chart", "--set-string", "pin=hunter2"],
    ["helm", "upgrade", "x", "chart", "--set-json", 'env=[{"name":"PIN","value":"hunter2"}]'],
    ["helm", "upgrade", "x", "chart", "--username", "bob", "--password", "hunter2"],
    [K, "set", "env", "deploy/x", "DB_PASSWORD=hunter2"],
    [K, "set", "env", "deploy/x", "PIN=hunter2 and=more"],
    [K, "set", "env", "deploy/x", "--env=PIN=hunter2"],
    [K, "set", "env", "deploy/x", "-e", "PIN=hunter2"],
    [K, "create", "configmap", "c", "--from-literal=url=postgres://u:hunter2@h/db"],
    [K, "create", "configmap", "c", "--from-literal", "pin=hunter2"],
    [K, "annotate", "deploy/web", "note=hunter2"],
    [K, "annotate", "deploy/web", "acme.io/note=hunter2"],
    [K, "label", "deploy/web", "acme.io/tier=hunter2", "--overwrite"],
    ["env", "PIN=hunter2", K, "apply", "-f", "x.yaml"],
    ["sh", "-c", f"{K} -n shop set env deploy/web PIN=hunter2 && {K} get po"],
    ["bash", "-lc", f"{K} patch cm c -p '{{\"data\":{{\"a\":\"hunter2\"}}}}'"],
    ["bash", "-c", f'{K} patch cm c --patch="data: {{a: hunter2}}"'],
    ["bash", "-c", f"{K} create configmap c --from-literal 'a b=hunter2 x'"],
    ["pwsh", "-Command", f"{K} set env deploy/web PIN=hunter2"],
    [K, "apply", "-f", "https://bob:hunter2@x.dev/a.yaml"],
    [K, "apply", "-f", "https://x.dev/a.yaml?sig=hunter2"],
]


@pytest.mark.parametrize("argv", SECRET, ids=lambda a: " ".join(a)[:60])
def test_a_value_is_never_shown(argv):
    assert "hunter2" not in mask_command(argv)


@pytest.mark.parametrize("argv,shown", [
    ([K, "-n", "shop", "scale", "deploy/web", "--replicas=3"], "kubectl -n shop scale deploy/web --replicas=3"),
    ([K, "set", "image", "deploy/web", "app=reg.acme.dev/web:2.1"], "kubectl set image deploy/web app=reg.acme.dev/web:2.1"),
    ([K, "set", "image", "deploy/web", "*=web@sha256:" + "a1" * 32], "kubectl set image deploy/web '*=web@sha256:" + "a1" * 32 + "'"),
    ([K, "set", "env", "deploy/web", "POOL=40", "OLD-"], "kubectl set env deploy/web POOL=… OLD-"),
    ([K, "apply", "-f", "k8s/web.yaml", "-n", "shop"], "kubectl apply -f k8s/web.yaml -n shop"),
    ([K, "patch", "deploy", "web", "-p", '{"spec":{"replicas":3}}'], "kubectl patch deploy web -p '{\"spec\":{\"replicas\":3}}'"),
    ([K, "patch", "deploy", "web", "--type=json", "-p", '[{"op":"replace","path":"/spec/replicas","value":3}]'],
     "kubectl patch deploy web --type=json -p '[{\"op\":\"replace\",\"path\":\"/spec/replicas\",\"value\":3}]'"),
    ([K, "patch", "deploy", "web", "-p", ENV],
     "kubectl patch deploy web -p '{\"spec\":{\"template\":{\"spec\":{\"containers\":[{\"name\":\"app\",\"image\":\"web:2\",\"env\":"
     "[{\"name\":\"DB_PASSWORD\",\"value\":\"…\"}]}]}}}}'"),
    (["helm", "upgrade", "web", "./chart", "--set", "image.tag=2", "--wait"], "helm upgrade web ./chart --set image.tag=… --wait"),
    ([K, "rollout", "undo", "deploy/web", "--to-revision=3"], "kubectl rollout undo deploy/web --to-revision=3"),
])
def test_what_a_person_needs_to_recognise_it_stays(argv, shown):
    assert mask_command(argv) == shown
