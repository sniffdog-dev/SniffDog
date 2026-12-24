"""What the website, the README and the guides name has to exist: commands, options, variables, tools, metrics, files and
prices. A doc that names something the program does not have fails here, before anybody tries it."""

import ast
import asyncio
import html
import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer

from backend.harness import causal, spread, undo
from backend.harness.prometheus import DEFAULT_QUERIES, load_queries, per_pod
from sniffdog import mcp, ui
from sniffdog.backends import LocalBackend
from sniffdog.cli import app

ROOT = Path(__file__).parents[1]
SITE = ROOT / "sniffdog-landing"
PLUGIN = ROOT / "integrations" / "claude-code"
PAGES = sorted([*(SITE / "src" / "pages").glob("*.tsx"), *(SITE / "src" / "components").glob("*.tsx")])
TEXTS = {p.relative_to(ROOT).as_posix(): p for p in [
    ROOT / "README.md", PLUGIN / "README.md", SITE / "src" / "content.ts", SITE / "src" / "routes.tsx",
    SITE / "src" / "llms-intro.md", SITE / "scripts" / "prerender.mjs",
    SITE / "public" / ".well-known" / "agent-skills" / "sniffdog" / "SKILL.md", *PAGES]}

# commands of the Team plan: they come with its add-on, which is not in this repository
TEAM = {"team " + c for c in ("access", "access log", "add", "export", "key", "list", "open", "passkey add", "plan", "policy",
                              "reissue", "remove", "report", "sent", "unlock")} | {"room"}
TEAM_OPTIONS = {"--admin", "--days", "--invoices", "--open", "--out", "--set", "--show", "-n", "-o"}
# what follows the word `sniffdog` where it is not a command: the name of the program, a server, a channel or a folder
NOT_COMMANDS = {"and", "command", "commands", "from", "looks", "on", "opens", "or", "says", "server", "shows", "tells", "to", "with"}


def text_of(name: str) -> str:
    """A text as its reader sees it: no comments, no entities, no JSX between the words of a command."""
    s = TEXTS[name].read_text(encoding="utf-8")
    if name.endswith((".tsx", ".ts", ".mjs")):
        s = re.sub(r"^\s*(//|\*|/\*\*?).*$", "", s, flags=re.M)
        s = re.sub(r"^import .*$", "", s, flags=re.M)
    return html.unescape(s).replace("\\n", "\n")


def tree() -> dict[str, set[str]]:
    """Every command of the program with its options; the short forms carry those of the command they stand for."""
    out: dict[str, set[str]] = {}

    def walk(cmd, path: str) -> None:
        out[path] = {o for p in cmd.params for o in (*p.opts, *p.secondary_opts) if o.startswith("-")} | {"--help"}
        for name, sub in (getattr(cmd, "commands", None) or {}).items():
            walk(sub, f"{path} {name}".strip())

    root = typer.main.get_command(app)
    walk(root, "")
    for short, long in type(root).ALIASES.items():
        words = [w for w in long if not w.startswith("-")]
        while words and " ".join(words) not in out:  # `try keep`: a word that `try` takes, not a command of its own
            words.pop()
        out[short] = out[" ".join(words)] | (TEAM_OPTIONS if long[0] == "team" else set())
    return out


TREE = tree()
COMMAND = re.compile(r"(?<![\w./~@:-])sniffdog(?![\w./:@-])(?P<rest>(?:[ ]+[^\s`<>{}\"'“”,;()|&]+)*)")


def commands_in(text: str) -> list[tuple[str, list[str]]]:
    """(the command as far as its words are commands, the options named with it) for each `sniffdog ...` in a text."""
    found = []
    for m in COMMAND.finditer(text):
        if re.search(r"\b(kubectl|uv tool|claude plugin|/plugin)\b[^\n`'\"“”;|]*$", text[:m.start()][-200:]):
            continue  # the name of an account, a package or a plugin in somebody else's command
        words = m["rest"].split()
        while words[:1] == ["sniffdog"]:  # `gemini mcp add sniffdog sniffdog mcp ...`: first a name, then the command
            words.pop(0)
        said = list(words)
        path: list[str] = []
        while words and " ".join([*path, words[0].rstrip(".:?!")]) in TREE | dict.fromkeys(TEAM):
            path.append(words.pop(0).rstrip(".:?!"))
            if said[len(path) - 1][-1] in ".:?!":
                words = []
        if not path and words and not words[0].startswith("-") and not re.fullmatch(r"[a-z]+[.:?!]*", words[0]):
            words = []  # `sniffdog …`, `sniffdog #`, a file name: the program itself
        own = words[:words.index("--")] if "--" in words else words
        found.append((" ".join(path) if path or not own or own[0].startswith("-") else "?" + own[0].rstrip(".:?!"),
                      [w.split("=")[0].rstrip(".:?!") for w in own if re.match(r"--?[a-z]", w)]))
    return found


@pytest.mark.parametrize("name", TEXTS)
def test_every_command_and_option_exists(name):
    wrong = []
    for command, options in commands_in(text_of(name)):
        if command.startswith("?"):
            if command[1:] not in NOT_COMMANDS:
                wrong.append(f"sniffdog {command[1:]}")
            continue
        known = TREE.get(command, set()) | (TEAM_OPTIONS if command in TEAM else set())
        wrong += [f"sniffdog {command} {o}" for o in options if o not in known]
    assert not wrong, f"{name} names what the program does not have: {sorted(set(wrong))}"


def test_the_reference_has_every_command():
    """docs/cli is where people look a command up: a new one belongs there, and hidden ones do not."""
    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    named = {c for c, _ in commands_in(page[page.index("export function CliDoc"):])}
    root = typer.main.get_command(app)
    top = {n for n, c in root.commands.items() if not c.hidden}
    shorts = {"approve", "reject", "keep", "undo", "timeline", "handover", "postmortem", "invite", "join", "bye"}
    missing = {c for c in top if not any(n == c or n.startswith(c + " ") for n in named)} - {"logout", "team", "gitops"}
    assert not missing, f"docs/cli does not name {sorted(missing)}"
    assert shorts <= {w for w in re.findall(r"[a-z]+", page[page.index("export function CliDoc"):])}


# ── variables ──

def test_every_variable_is_one_the_program_reads():
    code = "\n".join(p.read_text(encoding="utf-8") for d in ("sniffdog", "backend") for p in (ROOT / d).rglob("*.py"))
    code += "\n".join((SITE / "public" / f).read_text(encoding="utf-8") for f in ("install.sh", "install.ps1"))
    read = set(re.findall(r"\b(?:SNIFFDOG|OPENAI|ANTHROPIC|GROQ|GOOGLE|OPENROUTER)_[A-Z0-9_]+|\bDO_NOT_TRACK\b", code))
    for name in TEXTS:
        named = set(re.findall(r"\b(?:SNIFFDOG|OPENAI|ANTHROPIC|GROQ|GOOGLE|OPENROUTER)_[A-Z0-9_]+|\bDO_NOT_TRACK\b", text_of(name)))
        assert named <= read, f"{name} names variables nothing reads: {sorted(named - read)}"


# ── tools for agents, the plugin, the chat ──

def tools(team: bool) -> set[str]:
    server = mcp.build_server(LocalBackend(), agent="claude", agent_key=False, team_tools=team)
    listed = asyncio.run(server.list_tools())
    return {t.name for t in getattr(listed, "tools", listed)}


def test_the_mcp_page_and_the_readme_name_every_tool_and_no_other():
    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    page = page[page.index("export function McpDoc"):page.index("export function AgentsDoc")]
    readme = text_of("README.md")
    solo, all_of_them = tools(False), tools(True)
    for where, text in (("docs/mcp", page), ("README.md", readme[readme.index("| Tool | What it does |"):])):
        missing = {t for t in solo if not re.search(rf"\b{t}\b", text)}
        assert not missing, f"{where} does not name {sorted(missing)}"
    rows = set(re.findall(r"\[<code>([a-z_]+)</code>,", page))
    assert rows <= all_of_them | {"remember"}, f"docs/mcp names tools there are not: {sorted(rows - all_of_them)}"


def test_every_plugin_command_exists_and_the_page_has_them_all():
    skills = {p.parent.name for p in (PLUGIN / "skills").glob("*/SKILL.md")}
    for name in TEXTS:
        named = set(re.findall(r"/sniffdog:([a-z-]+)", text_of(name)))
        assert named <= skills, f"{name}: {sorted(named - skills)}"
    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    page = page[page.index("export function ClaudeCodeDoc"):page.index("const CURSOR")]
    missing = skills - set(re.findall(r"/sniffdog:([a-z-]+)", page)) - {"team", "handoff"}  # Team plan
    assert not missing, f"docs/claude-code does not name {sorted(missing)}"


def test_the_plugin_options_are_the_ones_on_the_page():
    config = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["userConfig"]
    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    page = page[page.index('<Section id="options"'):page.index('<Section id="scope"')]
    for key, option in config.items():
        assert re.sub(r" \(Team plan\)$", "", option["title"]) in page, f"docs/claude-code lacks the option '{option['title']}' ({key})"


def test_the_chat_commands_are_the_ones_on_the_page():
    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    page = page[page.index('<Section id="chat"'):page.index('<Section id="fixes"')]
    named = set(re.findall(r"(?<![\w<])(/[a-z]+)\b", page))
    assert named == set(ui.SLASH_COMMANDS)


# ── metrics and numbers ──

def test_the_metrics_table_names_every_metric():
    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    page = page[page.index('<Section id="metrics"'):page.index('<Section id="gitops"')]
    named = set(re.findall(r"<code>([a-z0-9_]+)</code>", page))
    assert set(DEFAULT_QUERIES) <= named, f"missing: {sorted(set(DEFAULT_QUERIES) - named)}"


def test_the_example_query_file_works(tmp_path):
    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    example = re.search(r"const QUERIES = String\.raw`(.*?)`;", page, re.S)[1]
    file = tmp_path / "queries.json"
    file.write_text(example, encoding="utf-8")
    ours = json.loads(example)
    queries = load_queries(str(file))
    for name, query in ours.items():
        assert queries[name] == query and "$namespace" in query and "$deployment" in query
        assert per_pod(query), "answered once per pod, or its verdicts are weaker"


def test_times_and_counts_are_the_ones_in_the_code():
    said = "\n".join(text_of(n) for n in TEXTS)
    assert (undo.MIN_SECONDS, undo.MAX_SECONDS, undo.DEFAULT_SECONDS) == (60, 24 * 3600, 600)
    assert "after 10 minutes unless you keep it" in said and "from 1 minute to 24 hours" in said
    assert (spread.FEWEST_COPIES, spread.MAX_COPIES) == (2, 5)
    assert "two to five copies on each side" in said


def test_prices_are_the_same_everywhere():
    content = (SITE / "src" / "content.ts").read_text(encoding="utf-8")
    price = {k: int(v) for k, v in re.findall(r"(\w+): (\d+)", re.search(r"TEAM_PRICE = \{(.*?)\}", content)[1])}
    allowed = {f"${price['monthly']}", f"${price['yearly']:,}", f"${price['extraPerson']}", "$0", "$99", "$100"}
    for name in TEXTS:
        if name.endswith(".mjs"):
            continue  # $1 is a part of a pattern there
        said = set(re.findall(r"\$\d[\d,]*", re.sub(r"\$\{[^}]*\}", "", text_of(name))))
        assert said <= allowed, f"{name}: {sorted(said - allowed)}"
        for people in re.findall(r"for (\d+) people", text_of(name)):
            assert int(people) == price["people"], name
        for days in re.findall(r"(\d+)-day (?:free )?trial", text_of(name)):
            assert int(days) == price["trialDays"], name
    opens = date.fromisoformat(re.search(r"CHECKOUT_FROM = '([\d-]+)'", content)[1])
    assert f"Subscriptions open {opens.day} {opens:%B %Y}" in text_of("README.md")


# ── files and links ──

def test_every_file_the_texts_point_to_is_there():
    for name in ("README.md", "integrations/claude-code/README.md"):
        base = TEXTS[name].parent
        for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", text_of(name)):
            if not re.match(r"[a-z]+:", target):
                assert (base / target).exists(), f"{name} links to {target}"
    for name in TEXTS:
        for path in re.findall(r"github\.com/sniffdog-dev/SniffDog/(?:blob|tree)/main/([\w./-]+)", text_of(name)):
            assert (ROOT / path).exists(), f"{name} links to {path}"


def test_the_sections_the_readme_links_to_exist():
    readme = text_of("README.md")
    heads = {re.sub(r"[^\w\- ]", "", h.strip().lower()).replace(" ", "-") for h in re.findall(r"^#+ (.*)$", readme, re.M)}
    links = set(re.findall(r"\]\(#([\w-]+)\)", readme))
    assert links <= heads, sorted(links - heads)


def test_the_ready_role_asks_for_what_the_program_reads():
    """The roles people copy from docs/install: every kind the look at the cluster reads, and the way to the metrics."""
    import yaml

    from backend.harness.checks.base import RESOURCES

    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    roles = {r["metadata"]["name"]: r for r in yaml.safe_load_all(re.search(r"const READ_ROLE = `(.*?)`;", page, re.S)[1]) if r and "rules" in r}
    allowed = {(g, res) for rule in roles["sniffdog-read"]["rules"] if {"get", "list"} <= set(rule["verbs"])
               for g in rule["apiGroups"] for res in rule["resources"]}
    for kind, (path, optional) in RESOURCES.items():
        group = path.split("/")[2] if path.startswith("/apis/") else ""
        assert (group, path.rsplit("/", 1)[-1]) in allowed, f"the role does not let Sniffdog read {kind}"
    assert roles["sniffdog-metrics"]["rules"] == [{"apiGroups": [""], "resources": ["services/proxy"], "verbs": ["get"]}]
    rules = [rule for r in roles.values() for rule in r["rules"]]
    assert {v for rule in rules for v in rule["verbs"]} <= {"get", "list", "watch"}
    assert not {res for rule in rules for res in rule["resources"]} & {"secrets", "*", "pods/exec", "pods/portforward"}


CLIENT_CALL = re.compile(r"\b(list|read|create|patch|replace|delete)_(?:namespaced_)?([a-z_]+?)(_for_all_namespaces|_status|_log|_scale)?\b")
PLURAL = {"network_policy": "networkpolicies", "namespace": "namespaces", "endpoints": "endpoints"}


def calls(*files: str) -> set[tuple[str, str]]:
    """(verb, resource) of every method of the Kubernetes client these files name."""
    from kubernetes import client

    known = {m for api in (client.CoreV1Api, client.AppsV1Api, client.BatchV1Api, client.DiscoveryV1Api, client.NetworkingV1Api,
                           client.RbacAuthorizationV1Api, client.CustomObjectsApi) for m in dir(api)}
    out = set()
    for file in files:
        for m in CLIENT_CALL.finditer((ROOT / file).read_text(encoding="utf-8")):
            if m[0] in known and "custom_object" not in m[0]:
                kind = PLURAL.get(m[2], m[2].replace("_", "") + "s")
                verb = {"read": "get", "replace": "update"}.get(m[1], m[1])
                out.add((verb, kind + {"_status": "/status", "_log": "/log", "_scale": "/scale"}.get(m[3] or "", "")))
    return out


def test_the_ready_role_covers_every_reading_call():
    import yaml

    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    role = next(yaml.safe_load_all(re.search(r"const READ_ROLE = `(.*?)`;", page, re.S)[1]))
    allowed = {(v, res) for rule in role["rules"] for v in rule["verbs"] for res in rule["resources"]}
    asked = calls("sniffdog/brief_cli.py", "sniffdog/cluster.py", "sniffdog/look.py", "sniffdog/alibi.py", "sniffdog/film.py", "sniffdog/backtest.py",
                  "sniffdog/blackbox.py", "backend/harness/changes.py")
    assert asked and asked <= allowed, f"the role people copy from docs/install lacks {sorted(asked - allowed)}"
    assert {("watch", "pods"), ("watch", "events")} <= allowed  # `brief --live` keeps both open


def test_the_permissions_tables_say_what_a_test_does():
    """When this list changes, change the tables on docs/install and in the README too."""
    changing = {c for c in calls("backend/harness/executors.py", "backend/harness/kinds.py", "backend/harness/copies.py") if c[0] not in ("get", "list")}
    assert changing == {("create", "deployments"), ("delete", "deployments"), ("create", "jobs"), ("delete", "jobs"), ("patch", "deployments"),
                        ("patch", "deployments/scale"), ("patch", "services"), ("patch", "configmaps"), ("patch", "resourcequotas"),
                        ("patch", "networkpolicies"), ("patch", "statefulsets"), ("patch", "statefulsets/scale"), ("patch", "daemonsets"),
                        ("delete", "pods"), ("create", "pods")}  # a pod is only made in a dry run
    assert {c for c in calls("backend/harness/parts.py") if c[0] not in ("get", "list")} == {
        ("create", "podevictions"), ("delete", "pods"), ("create", "cronjobs"), ("patch", "cronjobs"), ("delete", "cronjobs")}
    rows = {r"Test a fix on a copy": ("create, patch and delete on deployments", "deployments/status", "create and delete on jobs"),
            r"Test a fix on (?!a copy)": ("some of a workload's own pods", "patch on the statefulset, daemonset or deployment", "delete on pods",
                                          "pods/eviction", "sniffdog try"),
            r"Apply an approved fix": ("deployments/scale", "statefulsets/scale", "daemonsets", "resourcequota", "delete on pods")}
    for name in ("README.md", "sniffdog-landing/src/pages/Docs.tsx"):
        for start, words in rows.items():
            row = re.search(start + r".*", text_of(name))[0].replace("’", "'")
            for word in words:
                assert word in row, f"{name}: {word}"


# ── what the program says and keeps ──

def test_messages_the_help_pages_quote_are_the_program_s_own():
    page = text_of("sniffdog-landing/src/pages/Docs.tsx")
    code = " ".join(p.read_text(encoding="utf-8") for d in ("sniffdog", "backend") for p in (ROOT / d).rglob("*.py"))
    code += " ".join(causal.nothing_to_improve(SimpleNamespace(metric=m), causal.Judgement(
        causal.CONTINUE, 0, reason="the unchanged copy showed none")) for m in ("error_rate", "restart_count"))
    code = re.sub(r"\{[^{}]*\}", "…", re.sub(r'"\s*\n\s*f?"', "", code)).replace("’", "'")
    start = page.index('<Section id="couldnt-tell"')
    help_pages = page[start:page.index('<Section id="clone-safety"')] + page[page.index("export function TroubleshootingDoc"):]
    quoted = {q for q in re.findall(r"“([^”]+)”", help_pages) if q not in ("couldn’t tell", "GLIBC_2.34 not found", "prometheus", "forbidden")}
    assert len(quoted) >= 8
    for q in quoted:
        words = re.sub(r"\d+(?:s|%)?", "…", q.replace("’", "'"))
        assert words in re.sub(r"…[s%]?", "…", code), f"the program never says “{q}”"
    for message in ("No kubeconfig found", "The cluster rejected your credentials", "Can’t reach the cluster",
                    "The cluster’s certificate could not be verified"):
        assert message in help_pages and message.replace("’", "'") in code


def test_files_on_the_person_s_machine_have_these_names():
    from sniffdog.llm import KeyStore

    keys = KeyStore(home=Path("x"), keyring=None).file.name
    code = "\n".join(p.read_text(encoding="utf-8") for d in ("sniffdog", "backend") for p in (ROOT / d).rglob("*.py"))
    for name in TEXTS:
        text = text_of(name)
        for file in re.findall(r"~/\.sniffdog/([\w.-]+\w)", text):
            assert f'"{file}"' in code or f"/{file}" in code, f"{name}: nothing makes ~/.sniffdog/{file}"
        for place in re.finditer(r"~/\.sniffdog/(llm[\w.-]*\w)", text):
            assert place[1] == keys, f"{name}: keys are kept in {keys}, not in {place[1]}"


def test_the_gitops_examples_load(tmp_path):
    from backend.harness.gitops import GitOpsConfig

    examples = {"README.md": r"```yaml\n(repo:.*?)```", "sniffdog-landing/src/pages/Docs.tsx": r"const GITOPS = `(.*?)`;"}
    for name, pattern in examples.items():
        file = tmp_path / "gitops.yaml"
        file.write_text(re.search(pattern, text_of(name), re.S)[1], encoding="utf-8")
        config = GitOpsConfig.load(file)
        assert config.source_for("shop", "cart").file == "k8s/shop/cart.yaml", name
        assert config.source_for("shop", "checkout-api").format == "helm-values", name


def test_the_script_itself_reads_a_command_right():
    assert commands_in("run `sniffdog team plan --open`, then sniffdog doctor.") == [("team plan", ["--open"]), ("doctor", [])]
    assert commands_in("sniffdog try --for 5m -- kubectl set env --all") == [("try", ["--for"])]
    assert commands_in("sniffdog frobnicate now") == [("?frobnicate", [])]
    assert commands_in("gemini mcp add --scope user sniffdog sniffdog mcp --agent gemini") == [("mcp", ["--agent"])]
    assert commands_in("kubectl create token sniffdog -n monitoring; uv tool uninstall sniffdog") == []
    assert commands_in("Sniffdog reads; ~/.sniffdog/llm.json; /sniffdog:setup; sniffdog-guard") == []
    ast.parse(Path(__file__).read_text(encoding="utf-8"))
