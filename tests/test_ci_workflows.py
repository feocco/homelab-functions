import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SELECTOR = ROOT / "scripts" / "select-image-tags"
IMAGE = "ghcr.io/feocco/homelab-functions"
TIP = "a" * 40
OLDER = "b" * 40
FIRST_PARTY_ACTION_OWNERS = frozenset({"actions", "github"})
COMMIT_SHA = re.compile(r"^[0-9a-fA-F]{40}$")


def indented_block(document: str, marker: str) -> list[str]:
    lines = document.splitlines()
    start = lines.index(marker)
    indentation = len(marker) - len(marker.lstrip())
    block: list[str] = []
    for line in lines[start + 1 :]:
        if not line.strip():
            continue
        if len(line) - len(line.lstrip()) <= indentation:
            break
        block.append(line)
    return block


def run_lines(job: list[str]) -> list[str]:
    return [line.strip() for line in job if line.strip().startswith("run:")]


def _select(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SELECTOR)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def _event(**overrides: str) -> dict[str, str]:
    env = {
        "EVENT_NAME": "workflow_run",
        "TESTS_CONCLUSION": "success",
        "TESTS_EVENT": "push",
        "TESTS_HEAD_BRANCH": "main",
        "BUILD_SHA": TIP,
        "DEFAULT_BRANCH_SHA": TIP,
        "REF": "refs/heads/main",
        "IMAGE_NAME": IMAGE,
    }
    env.update(overrides)
    return env


@pytest.mark.parametrize(
    ("env", "code", "tags"),
    [
        pytest.param(_event(), 0, {f"{IMAGE}:{TIP}", f"{IMAGE}:latest"}, id="current-main"),
        pytest.param(
            _event(BUILD_SHA=OLDER),
            0,
            {f"{IMAGE}:{OLDER}"},
            id="older-green-main-does-not-move-latest",
        ),
        pytest.param(
            _event(EVENT_NAME="workflow_dispatch"),
            0,
            {f"{IMAGE}:{TIP}", f"{IMAGE}:latest"},
            id="manual-main",
        ),
        pytest.param(
            _event(
                EVENT_NAME="workflow_dispatch", REF="refs/heads/probe/latest-gate", BUILD_SHA=OLDER
            ),
            0,
            {f"{IMAGE}:{OLDER}"},
            id="manual-other-ref-does-not-move-latest",
        ),
        *[
            pytest.param(_event(TESTS_CONCLUSION=conclusion), 2, set(), id=conclusion or "missing")
            for conclusion in ("failure", "cancelled", "skipped", "")
        ],
        pytest.param(_event(TESTS_EVENT="pull_request"), 2, set(), id="pull-request"),
        pytest.param(_event(TESTS_HEAD_BRANCH="feature"), 2, set(), id="push-not-main"),
        pytest.param(
            _event(EVENT_NAME="workflow_dispatch", TESTS_CONCLUSION="failure"),
            2,
            set(),
            id="manual-failure",
        ),
        pytest.param(
            _event(EVENT_NAME="workflow_dispatch", TESTS_CONCLUSION="skipped"),
            2,
            set(),
            id="manual-skipped",
        ),
        pytest.param(_event(BUILD_SHA=""), 2, set(), id="missing-commit"),
        pytest.param(_event(EVENT_NAME="push"), 2, set(), id="raw-push"),
    ],
)
def test_image_tags_follow_the_tests_result(env: dict[str, str], code: int, tags: set[str]) -> None:
    result = _select(env)
    assert result.returncode == code
    assert set(result.stdout.splitlines()) == tags
    if code != 0:
        assert result.stdout == ""


def test_pull_request_workflow_is_read_only_and_runs_the_suite():
    workflow = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")

    assert indented_block(workflow, "on:") == [
        "  pull_request:",
        "  push:",
        "    branches: [main]",
        "  workflow_call:",
    ]
    assert indented_block(workflow, "permissions:") == ["  contents: read"]
    test_job = indented_block(workflow, "  test:")
    assert "    runs-on: ubuntu-latest" in test_job
    assert run_lines(test_job) == [
        "run: npm install -g @mermaid-js/mermaid-cli@12.2.0",
        "run: scripts/verify --job test",
    ]
    assert "actions/setup-node@" in "\n".join(test_job)

    assert "    permissions:" not in test_job
    assert "if:" not in workflow
    assert "continue-on-error:" not in workflow
    assert "write" not in workflow


def test_pull_request_workflow_runs_ruff_and_pyright_through_verify():
    workflow = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    lint_job = indented_block(workflow, "  lint:")
    assert "    runs-on: ubuntu-latest" in lint_job
    assert run_lines(lint_job) == [
        "run: scripts/verify --job lint",
        "run: scripts/check-lock-export",
    ]
    assert any(
        "uses: astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2" in line
        for line in lint_job
    )
    assert "    permissions:" not in lint_job
    verify = (ROOT / "scripts/verify").read_text(encoding="utf-8")
    assert "pip install -q --require-hashes --only-binary=:all: -r requirements-dev.txt" in verify
    assert "pip install -q --no-deps -e ." in verify
    for step in ('ruff" check .', 'ruff" format --check .', 'pyright" --pythonpath'):
        assert step in verify


def test_pull_request_workflow_runs_secret_scan_through_verify():
    workflow = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    job = indented_block(workflow, "  secret-scan:")
    assert "    runs-on: ubuntu-latest" in job
    assert "run: scripts/verify --job secret-scan" in run_lines(job)
    assert "    permissions:" not in job
    verify = (ROOT / "scripts/verify").read_text(encoding="utf-8")
    assert "scripts/check-secret-scan" in verify


def test_migration_guard_runs_through_verify():
    workflow = (ROOT / ".github/workflows/migration-guard.yml").read_text(encoding="utf-8")
    guard_job = indented_block(workflow, "  destructive-migration-guard:")
    assert "run: scripts/verify --job migration-guard" in run_lines(guard_job)


def test_verify_lists_every_ci_job():
    result = subprocess.run(
        [str(ROOT / "scripts/verify"), "--list"], capture_output=True, text=True, check=True
    )
    assert result.stdout.split() == ["test", "lint", "secret-scan", "migration-guard"]


def test_container_registry_write_permission_is_publish_job_scoped():
    workflow = (ROOT / ".github/workflows/container.yml").read_text(encoding="utf-8")
    assert indented_block(workflow, "permissions:") == ["  contents: read"]
    publish_job = indented_block(workflow, "  publish:")
    permissions_at = publish_job.index("    permissions:")
    assert publish_job[permissions_at + 1 : permissions_at + 3] == [
        "      contents: read",
        "      packages: write",
    ]
    assert workflow.count("packages: write") == 1


def test_container_publishes_the_tested_sha_only_after_main_tests_succeed():
    workflow = (ROOT / ".github/workflows/container.yml").read_text(encoding="utf-8")
    triggers = "\n".join(indented_block(workflow, "on:"))
    assert "push:" not in triggers
    assert "workflow_run:" in triggers
    assert 'workflows: ["Tests"]' in triggers
    assert "types: [completed]" in triggers
    assert "workflow_dispatch:" in triggers
    manual = "\n".join(indented_block(workflow, "  test-before-publish:"))
    assert "github.event_name == 'workflow_dispatch'" in manual
    assert "uses: ./.github/workflows/tests.yml" in manual
    publish = indented_block(workflow, "  publish:")
    joined = "\n".join(publish)
    assert "needs: [test-before-publish]" in workflow
    assert "github.event.workflow_run.conclusion == 'success'" in joined
    assert "github.event.workflow_run.event == 'push'" in joined
    assert "github.event.workflow_run.head_branch == 'main'" in joined
    assert "needs.test-before-publish.result == 'success'" in joined
    assert "github.event.workflow_run.head_sha" in joined
    assert "scripts/select-image-tags" in joined
    assert "tags: ${{ steps.tags.outputs.tags }}" in joined
    assert ":latest" not in workflow


def test_lock_export_check_covers_every_committed_requirements_file():
    script = (ROOT / "scripts/check-lock-export").read_text(encoding="utf-8")
    assert "lock --check" in script
    for name in ("requirements.txt", "requirements-dev.txt", "requirements-build.txt"):
        assert f"check_export {name} " in script
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "-r requirements-build.txt" in dockerfile
    assert "--no-build-isolation ." in dockerfile


def workflow_uses_values(document: str) -> list[str]:
    values: list[str] = []
    for line in document.splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            stripped = stripped[2:].lstrip()
        if not stripped.startswith("uses:"):
            continue
        value = stripped.removeprefix("uses:").strip().split("#", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values.append(value)
    return values


def requires_commit_sha_pin(uses: str) -> bool:
    if uses.startswith("./"):
        return False
    owner = uses.split("/", 1)[0].lower()
    return owner not in FIRST_PARTY_ACTION_OWNERS


def is_commit_sha_pin(uses: str) -> bool:
    if "@" not in uses:
        return False
    return bool(COMMIT_SHA.fullmatch(uses.rsplit("@", 1)[1]))


@pytest.mark.parametrize(
    "uses",
    [
        "actions/checkout@v6",
        "github/codeql-action/analyze@v3",
        "./.github/workflows/tests.yml",
    ],
)
def test_first_party_and_local_workflow_uses_are_exempt_from_sha_pins(uses: str) -> None:
    assert not requires_commit_sha_pin(uses)


def test_mutable_third_party_action_tag_requires_a_commit_sha() -> None:
    uses = "docker/foo@v4"
    assert requires_commit_sha_pin(uses)
    assert not is_commit_sha_pin(uses)


def test_workflow_uses_values_reads_compact_step_form() -> None:
    document = """
      - uses: docker/foo@v4
      - uses: "docker/bar@v4"
        uses: docker/baz@v4
    """
    assert workflow_uses_values(document) == [
        "docker/foo@v4",
        "docker/bar@v4",
        "docker/baz@v4",
    ]


def test_third_party_workflow_actions_are_pinned_to_commit_shas() -> None:
    unpinned: list[str] = []
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for uses in workflow_uses_values(path.read_text(encoding="utf-8")):
            if requires_commit_sha_pin(uses) and not is_commit_sha_pin(uses):
                unpinned.append(f"{path.name}: {uses}")
    assert unpinned == [], "unpinned third-party uses: " + "; ".join(unpinned)
