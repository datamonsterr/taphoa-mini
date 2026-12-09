"""Repository policy checks using only the Python standard library."""

import fnmatch
import os
import re
import subprocess
import tomllib
import unittest
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "apps/backend"
MOBILE = REPO / "apps/mobile/src"

RUST_MAX_LINES = 950
MOBILE_MAX_LINES = 650
RUST_LEGACY_ALLOWLIST = {"apps/backend/crates/api/src/recognition/reranker.rs": 964}
MOBILE_LEGACY_ALLOWLIST = {}

BANNED_DOC_PREFIXES = (
    "ml/reports/",
    "ml/notebooks/",
    "apps/backend/eval/results/",
    "docs/design/audit-2026-11-07/",
    "docs/plans/",
    "docs/specs/assistant/dod/",
    "docs/specs/voice/screenshots/",
)
BANNED_DOC_PATHS = {
    "docs/design/audit-2026-11-07.md",
    "docs/specs/assistant/dod-report.md",
    "docs/specs/assistant/issue-58-investigation.md",
    "docs/specs/assistant/epics.md",
    "docs/specs/voice/dod-report.md",
    "docs/specs/voice/epics.md",
    "docs/specs/voice/speech-options.md",
    "docs/specs/backend-epics.md",
    "docs/specs/e3-catalog-test-plan.md",
    "docs/specs/e4-sales-money-plan.md",
    "docs/specs/e6-sync-events-plan.md",
    "docs/specs/monorepo-setup.md",
    "docs/operations/railway-prod-sin-migration.md",
    "docs/adr/0006-telemetry-routing.md",
    "docs/architecture.md",
    "docs/data-model.md",
    "docs/deploy.md",
    "apps/mobile/CLERK.md",
    "ml/autoresearch/README.md",
    "ml/autoresearch/STATE.md",
    "ml/edge/README.md",
    "ml/edge/RESULTS.md",
    "ml/gate/README.md",
    "apps/backend/scripts/recognition-evidence.md",
    "apps/backend/scripts/scan-search-evidence.md",
    "scripts/metrics/recognition-evidence.md",
    "apps/backend/crates/api/src/assistant/fixtures/README.md",
}

YAML_COMMENT = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:''|[^'])*'|(?<!\S)#.*''')
YAML_KEY = re.compile(r'''(?P<key>"[^"]+"|'[^']+'|[^\s\[\]{},:]+):(?:\s+|$)(?P<value>.*)''')
YAML_BLOCK_SCALAR = re.compile(r"[|>](?:[1-9][+-]?|[+-][1-9]?)?")
YAML_ITEM = re.compile(r"-(?:\s+|$)")
YAML_FLOW_TOKEN = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:''|[^'])*'|\$\{\{.*?\}\}|[\[\]{},]''')
NON_LINUX_RUNNER = re.compile(r"(?<![\w-])(?:macos|windows)-", re.IGNORECASE)
EAS_E2E = re.compile(r"\b(?:maestro|detox|e2e|playwright\s+test)\b", re.IGNORECASE)
EAS_CI_CHECK = re.compile(
    r"\b(?:expo\s+lint|tsc\b[^\n;&|]*\s--noEmit\b|jest|expo-doctor)\b"
    r"|\b(?:pnpm|npm|yarn|bun)\s+(?:run\s+)?(?:lint|typecheck|test(?:[:\w-]*))(?=\s|$|[;&|])"
)
MARKDOWN_FENCE = re.compile(r"^\s*(?:>\s*)*(`{3,}|~{3,})(.*)$")
MARKDOWN_LINK_OR_CODE = re.compile(
    r"(?<!\\)\[(?:\\.|[^\[\]\\]|\[[^\[\]]*\])*\]\(\s*"
    r"(?:<(?P<angle>[^<>\n]*)>|(?P<bare>(?:\\.|[^\s()\\]|\((?:\\.|[^\s()\\])*\))*))"
    r"(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^()]*\)))?\s*\)"
    r"|(?<![\\`])(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)",
    re.DOTALL,
)
TS_TOKEN = re.compile(
    r'''(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)'''
    r'''|(?P<string>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)'''
    r"|[\w$]+|[^\s]",
    re.DOTALL,
)
BANNED_UI_IMPORTS = ("@/features/", "@/lib/api/", "@/test/")


def read_text(path):
    return path.read_text(encoding="utf-8")


def read_toml(path):
    with path.open("rb") as stream:
        return tomllib.load(stream)


def tracked_paths():
    output = subprocess.check_output(["git", "ls-files", "-z"], cwd=REPO)
    return os.fsdecode(output).split("\0")[:-1]


def unquote_yaml(value):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


@dataclass
class YamlNode:
    text: str
    children: list["YamlNode"] = field(default_factory=list)
    literal: list[str] = field(default_factory=list)

    @property
    def key(self):
        match = YAML_KEY.fullmatch(self.text)
        return unquote_yaml(match["key"]) if match else None

    @property
    def value(self):
        match = YAML_KEY.fullmatch(self.text)
        return match["value"] if match else self.text

    def get(self, key):
        return next((child for child in self.mapping() if child.key == key), None)

    def mapping(self):
        if self.value.startswith("{"):
            return [YamlNode(part) for part in flow_parts(self.value)]
        return self.children

    def items(self):
        if self.value.startswith("["):
            return [YamlNode(part) for part in flow_parts(self.value)]
        return [
            child.children[0] if len(child.children) == 1 and not child.children[0].key else child
            for child in self.children
            if child.text == "-"
        ]

    def values(self):
        yield self.value
        yield from self.literal
        for child in self.children:
            yield from child.values()


def flow_parts(value):
    """Split an inline list or mapping at commas outside nested values."""
    if value[-1:] != {"[": "]", "{": "}"}[value[0]]:
        raise ValueError(f"Expected a single-line YAML flow collection: {value}")
    content = value[1:-1]
    start = depth = 0
    for match in YAML_FLOW_TOKEN.finditer(content):
        token = match[0]
        if token in {"[", "{"}:
            depth += 1
        elif token in {"]", "}"}:
            depth -= 1
        elif token == "," and depth == 0:
            yield content[start:match.start()].strip()
            start = match.end()
    if content[start:].strip():
        yield content[start:].strip()


def yaml_block(lines):
    """Read block mappings and sequences in workflow YAML and skill frontmatter.

    Consume literal and folded scalars before checking indentation so shell
    scripts and embedded YAML cannot supply workflow keys.
    """
    root = YamlNode("")
    stack = [(-1, root)]
    scalar_indent = None
    for line in lines:
        indent = len(line) - len(line.lstrip(" "))
        if scalar_indent is not None:
            if not line.strip() or indent > scalar_indent:
                stack[-1][1].literal.append(line)
                continue
            scalar_indent = None
        content = YAML_COMMENT.sub(
            lambda match: "" if match[0].startswith("#") else match[0], line.strip()
        ).rstrip()
        if not content or content in {"---", "..."}:
            continue
        item = YAML_ITEM.match(content)
        while stack[-1][0] >= indent:
            parent_indent, parent = stack[-1]
            # YAML also allows sequence markers aligned with the enclosing key.
            if item and parent_indent == indent and parent.key and not parent.value:
                break
            stack.pop()
        if item:
            node = YamlNode("-")
            stack[-1][1].children.append(node)
            stack.append((indent, node))
            indent += item.end()
            content = content[item.end():]
            if not content:
                continue
        node = YamlNode(content)
        stack[-1][1].children.append(node)
        stack.append((indent, node))
        if node.key and YAML_BLOCK_SCALAR.fullmatch(node.value):
            scalar_indent = indent
    return root


def mobile_sources(root):
    return sorted(
        path
        for suffix in ("*.ts", "*.tsx")
        for path in root.rglob(suffix)
        if not fnmatch.fnmatchcase(path.name, "*.test.*")
    )


def unfenced_markdown(text):
    fence = None
    for line in text.splitlines(keepends=True):
        match = MARKDOWN_FENCE.match(line)
        if fence is None:
            if match:
                fence = match[1]
                yield "\n"
            else:
                yield line
        else:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = None
            yield "\n"


class RepoRulesTests(unittest.TestCase):
    def read_workflows(self, pattern):
        paths = sorted(REPO.glob(pattern))
        self.assertTrue(paths, f"No workflows in {pattern}")
        for path in paths:
            yield path.relative_to(REPO), yaml_block(read_text(path).splitlines())

    def require_block(self, parent, key):
        value = parent.get(key)
        self.assertIsNotNone(value, f"Missing {key}")
        self.assertFalse(value.value, f"Expected a block mapping for {key}")
        self.assertTrue(value.children, f"Empty {key} block")
        return value

    def workflow_jobs(self, workflow):
        jobs = workflow.get("jobs")
        self.assertIsNotNone(jobs, "Missing workflow jobs")
        self.assertTrue(jobs.mapping(), "Expected a non-empty jobs mapping")
        for job in jobs.mapping():
            self.assertIsNotNone(job.key, "Expected a job mapping")
            self.assertTrue(job.mapping(), f"Expected a non-empty mapping for {job.key}")
            yield job

    def test_github_workflows_hygiene(self):
        for path, workflow in self.read_workflows(".github/workflows/*.yml"):
            with self.subTest(workflow=path):
                concurrency = self.require_block(workflow, "concurrency")
                events = workflow.get("on")
                self.assertIsNotNone(events, "Missing workflow triggers")
                pr = events.get("pull_request")
                event_names = [unquote_yaml(event.value) for event in events.items()]
                is_pr = pr is not None or "pull_request" in [*event_names, unquote_yaml(events.value)]
                if is_pr:
                    cancel = concurrency.get("cancel-in-progress")
                    self.assertIsNotNone(cancel, "Missing concurrency.cancel-in-progress")
                    self.assertEqual(cancel.value.lower(), "true")
                uses_paths_filter = False
                for job in self.workflow_jobs(workflow):
                    with self.subTest(job=job.key):
                        timeout = job.get("timeout-minutes")
                        self.assertTrue(
                            timeout and timeout.value not in {"", "null", "~"}, "Missing timeout-minutes"
                        )
                        if not is_pr:
                            continue
                        runner = job.get("runs-on")
                        if runner:
                            self.assertNotRegex("\n".join(runner.values()), NON_LINUX_RUNNER)
                        steps = job.get("steps")
                        if steps:
                            for step in steps.items():
                                action = step.get("uses")
                                if action and unquote_yaml(action.value).startswith("dorny/paths-filter@"):
                                    uses_paths_filter = True
                if is_pr:
                    paths = pr.get("paths") if pr else None
                    self.assertTrue(
                        uses_paths_filter or (paths and paths.items()),
                        "PRs need on.pull_request.paths or a dorny/paths-filter step",
                    )

    def test_eas_workflows_hygiene(self):
        for path, workflow in self.read_workflows("apps/mobile/.eas/workflows/*.yml"):
            with self.subTest(workflow=path):
                self.require_block(workflow, "concurrency")
                events = workflow.get("on")
                push = events.get("push") if events else None
                self.assertIsNotNone(push, "Missing on.push")
                paths = push.get("paths")
                self.assertTrue(paths and paths.items(), "Missing on.push.paths")
                for job in self.workflow_jobs(workflow):
                    with self.subTest(job=job.key):
                        steps = [job]
                        job_steps = job.get("steps")
                        if job_steps:
                            steps.extend(job_steps.items())
                        hooks = job.get("hooks")
                        if hooks:
                            for hook in hooks.mapping():
                                steps.extend(hook.items())
                        for step in steps:
                            for key in ("type", "uses", "run"):
                                node = step.get(key)
                                if node:
                                    if node.literal:
                                        separator = " " if node.value.startswith(">") else "\n"
                                        command = separator.join(
                                            line.strip() for line in node.literal if not line.lstrip().startswith("#")
                                        )
                                    else:
                                        command = unquote_yaml(node.value)
                                    self.assertNotRegex(command, EAS_E2E)
                                    if key == "run":
                                        self.assertNotRegex(command, EAS_CI_CHECK)

    def test_mobile_cng_no_generated_native_dirs(self):
        generated = [
            path for path in tracked_paths() if path.startswith(("apps/mobile/ios/", "apps/mobile/android/"))
        ]
        self.assertEqual(generated, [], "Generated native files must stay out of Git")

    def test_rust_test_helper_rsa_optimization(self):
        packages = read_toml(BACKEND / "Cargo.toml")["profile"]["dev"]["package"]
        for package in ("rsa", "num-bigint-dig"):
            with self.subTest(package=package):
                self.assertEqual(packages[package]["opt-level"], 3)
        helper = read_text(BACKEND / "crates/api/tests/common/clerk.rs")
        self.assertRegex(
            helper,
            r"(?ms)^\s*(?:pub\s+)?static\s+(?P<key>\w+)\s*:\s*(?:std::sync::)?"
            r"(?:LazyLock\s*<[^;]+?=\s*(?:std::sync::)?LazyLock::new\s*\("
            r"|OnceLock\s*<[^;]+;.*?\b(?P=key)\s*\.\s*get_or_init\s*\()",
            "Expected a static OnceLock or LazyLock used to initialize the test key",
        )

    def test_deny_toml_ignores_documented(self):
        ignores = read_toml(BACKEND / "deny.toml")["advisories"].get("ignore", [])
        self.assertIsInstance(ignores, list)
        for index, entry in enumerate(ignores):
            with self.subTest(index=index, entry=entry):
                self.assertIsInstance(entry, dict)
                for key in ("id", "reason"):
                    self.assertIsInstance(entry.get(key), str, f"Missing advisory {key}")
                    self.assertTrue(entry[key].strip(), f"Empty advisory {key}")

    def test_claude_md_delegates_to_agents_md(self):
        for path in ("CLAUDE.md", "apps/mobile/CLAUDE.md"):
            with self.subTest(path=path):
                self.assertEqual(read_text(REPO / path).strip(), "@AGENTS.md")

    def test_no_unstructured_doc_slop_paths(self):
        banned = [
            path for path in tracked_paths()
            if path in BANNED_DOC_PATHS or path.startswith(BANNED_DOC_PREFIXES)
            or PurePosixPath("/", path).match("/docs/specs/assistant/x*-plan.md")
            or (path.startswith("packages/eval/results/") and path != "packages/eval/results/.gitkeep")
        ]
        self.assertEqual(banned, [], "Unstructured or generated output tracked in Git")

    def test_project_skills_structure(self):
        skills = sorted(REPO.glob(".agents/skills/*/SKILL.md"))
        self.assertGreaterEqual(len(skills), 4)
        for path in skills:
            with self.subTest(skill=path.parent.name):
                lines = read_text(path).splitlines()
                self.assertLessEqual(len(lines), 150)
                self.assertTrue(lines and lines[0] == "---", "Missing YAML frontmatter")
                self.assertIn("---", lines[1:], "Unterminated YAML frontmatter")
                frontmatter = yaml_block(lines[1:lines.index("---", 1)])
                name = frontmatter.get("name")
                self.assertEqual(unquote_yaml(name.value) if name else None, path.parent.name)
                description = frontmatter.get("description")
                self.assertIsNotNone(description, "Missing description")
                if YAML_BLOCK_SCALAR.fullmatch(description.value):
                    content = " ".join(description.literal)
                else:
                    self.assertFalse(description.children or description.value.startswith(("[", "{")))
                    self.assertNotIn(description.value.lower(), {"null", "~"})
                    content = unquote_yaml(description.value)
                self.assertTrue(content.strip(), "Empty skill description")

    def test_markdown_internal_links_resolve(self):
        paths = [REPO / name for name in ("AGENTS.md", "README.md", "CONTEXT.md", "docs/PRD.md")]
        for pattern in (".agents/skills/**/*.md", "docs/adr/*.md", "docs/design/*.md", "docs/specs/**/*.md"):
            paths.extend(sorted(REPO.glob(pattern)))
        failures = []
        for path in paths:
            text = "".join(unfenced_markdown(read_text(path)))
            for match in MARKDOWN_LINK_OR_CODE.finditer(text):
                if match["ticks"]:
                    continue
                target = match["angle"] if match["angle"] is not None else match["bare"]
                if target.lower().startswith(("http://", "https://", "mailto:", "#")):
                    continue
                raw_path = re.sub(r"\\([^\w\s])", r"\1", target.partition("#")[0])
                resolved = (path.parent / unquote(raw_path)).resolve()
                if not resolved.is_relative_to(REPO) or not resolved.exists():
                    line = text.count("\n", 0, match.start()) + 1
                    failures.append(f"{path.relative_to(REPO)}:{line}: {target}")
        self.assertEqual(failures, [], "Broken or out-of-repository links")

    def test_backend_crate_layering(self):
        workspace = read_toml(BACKEND / "Cargo.toml")["workspace"].get("dependencies", {})
        forbidden = {
            "recognition": {"taphoa-api", "taphoa-infer", "axum", "sqlx", "redis"},
            "infer": {"taphoa-api", "sqlx", "redis"},
        }
        for crate, banned in forbidden.items():
            manifest = read_toml(BACKEND / "crates" / crate / "Cargo.toml")
            for target, tables in [("all targets", manifest), *manifest.get("target", {}).items()]:
                for kind in ("dependencies", "dev-dependencies"):
                    with self.subTest(crate=crate, target=target, kind=kind):
                        for name, config in tables.get(kind, {}).items():
                            if isinstance(config, dict) and config.get("workspace"):
                                config = workspace.get(name, config)
                            package = config.get("package", name) if isinstance(config, dict) else name
                            self.assertNotIn(package, banned)

    def test_mobile_ui_layering(self):
        failures = []
        for root in (MOBILE / "theme", MOBILE / "components/ui"):
            for path in mobile_sources(root):
                text = read_text(path)
                tokens = [token for token in TS_TOKEN.finditer(text) if token.lastgroup != "comment"]
                for index, token in enumerate(tokens):
                    if token.lastgroup != "string" or not token[0][1:-1].startswith(BANNED_UI_IMPORTS):
                        continue
                    previous = [item[0] for item in tokens[max(0, index - 2):index]]
                    if previous and (
                        previous[-1] in {"from", "import"} or previous in (["import", "("], ["require", "("])
                    ):
                        line = text.count("\n", 0, token.start()) + 1
                        failures.append(f"{path.relative_to(REPO)}:{line}: {token[0]}")
        self.assertEqual(failures, [], "UI and theme cannot import app features, API, or test helpers")

    def assert_size_ratchet(self, sources, limit, allowlist):
        self.assertEqual(sorted(set(allowlist) - sources.keys()), [], "Missing legacy source files")
        for path, lines in sources.items():
            with self.subTest(path=path):
                if path in allowlist:
                    self.assertGreater(lines, limit, "Remove this stale allowlist entry")
                self.assertLessEqual(lines, allowlist.get(path, limit), "Source file exceeds its line ceiling")

    def test_production_source_file_size_ratchet(self):
        rust_sources = {}
        for path in sorted(BACKEND.glob("crates/*/src/**/*.rs")):
            if path.name == "tests.rs" or path.name.endswith("_tests.rs"):
                continue
            lines = read_text(path).splitlines()
            first_test = next(
                (i for i, line in enumerate(lines) if re.match(r"\s*#\[\s*cfg\s*\(\s*test\s*\)\s*\]", line)),
                len(lines),
            )
            rust_sources[path.relative_to(REPO).as_posix()] = first_test
        mobile = {
            path.relative_to(REPO).as_posix(): len(read_text(path).splitlines())
            for path in mobile_sources(MOBILE) if not path.is_relative_to(MOBILE / "test")
        }
        self.assert_size_ratchet(rust_sources, RUST_MAX_LINES, RUST_LEGACY_ALLOWLIST)
        self.assert_size_ratchet(mobile, MOBILE_MAX_LINES, MOBILE_LEGACY_ALLOWLIST)
