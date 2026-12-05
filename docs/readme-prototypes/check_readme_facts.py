"""Prototype drift checks for the three README options.

Run from the repo root: `python docs/readme-prototypes/check_readme_facts.py a|b|c [--write]`.

Every check compares prose to the same registries that render `GET /docs`
(`ACCESS_VECTOR`, `CONSUMERS`), so no second source of truth is introduced.
`--write` regenerates `c/llms.txt`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from homelab.access import ACCESS_VECTOR, HTTP_ONLY_OPERATIONS
from homelab.consumers import CONSUMERS

HERE = Path(__file__).resolve().parent
REPO = "https://github.com/feocco/homelab-functions/blob/main"
SUMMARY = (
    "> A broker with a fixed list of named homelab actions (notifications, feedback, "
    "catalog, workflow reports, PR reviews, catch-up, credits). Not a Home Assistant proxy."
)
SHAPES = "Every action is available over HTTP, the Python client and an MCP tool with the same id."


def domains() -> set[str]:
    found = {operation.domain for operation in ACCESS_VECTOR}
    if HTTP_ONLY_OPERATIONS:
        found.add("Pebble ring")
    return found


def render_llms_txt() -> str:
    lines = [
        "# homelab-functions",
        "",
        SUMMARY,
        "",
        "Base URL: https://homelab-functions.home.feocco.com/",
        "",
        SHAPES,
        "",
    ]
    by_domain: dict[str, list[str]] = {}
    for operation in ACCESS_VECTOR:
        by_domain.setdefault(operation.domain, []).append(
            f"- [{operation.operation_id}](docs#op-{operation.operation_id}): {operation.summary}"
        )
    for name, items in by_domain.items():
        lines += [f"## {name}", "", *items, ""]
    lines += [
        "## Contract",
        "",
        "- [OpenAPI](openapi.json): machine-readable schema for every protected action",
        "- [API reference](docs): generated reference with examples and recipes",
        "",
        "## Working on the code",
        "",
        f"- [AGENTS.md]({REPO}/AGENTS.md): commands, rules and invariants",
        f"- [Architecture]({REPO}/docs/architecture.md): design rationale and the caller table",
        "",
    ]
    return "\n".join(lines)


def common(option: Path) -> list[str]:
    errors = []
    readme = (option / "README.md").read_text(encoding="utf-8")
    if re.findall(r"/v1/[A-Za-z0-9_{}.-]+", readme):
        errors.append("README lists /v1 routes; those belong on GET /docs")
    if re.search(r"pip install|docker |\.env|HOMELAB_FUNCTIONS_TOKEN", readme):
        errors.append("README has install or environment detail; that belongs in AGENTS.md")
    for target in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", readme):
        if not target.startswith("http") and not (option / target).resolve().exists():
            errors.append(f"README links to missing file {target}")
    return errors


def markers(text: str, pattern: str) -> set[str]:
    return {item.strip() for match in re.findall(pattern, text) for item in match.split(",")}


def check_a(option: Path) -> list[str]:
    readme = (option / "README.md").read_text(encoding="utf-8")
    covered = markers(readme, r"<!-- covers: ([^>]*?) -->")
    return [f"README table misses domain {d}" for d in sorted(domains() - covered)] + [
        f"README table names unknown domain {d}" for d in sorted(covered - domains())
    ]


def check_b(option: Path) -> list[str]:
    readme = (option / "README.md").read_text(encoding="utf-8")
    covered = markers(readme, r"%% covers: (.*)")
    expected = {consumer.slug for consumer in CONSUMERS}
    return [f"diagram misses caller {s}" for s in sorted(expected - covered)] + [
        f"diagram names unknown caller {s}" for s in sorted(covered - expected)
    ]


def check_c(option: Path) -> list[str]:
    path = option / "llms.txt"
    if "--write" in sys.argv:
        path.write_text(render_llms_txt(), encoding="utf-8")
    if path.read_text(encoding="utf-8") != render_llms_txt():
        return ["llms.txt is stale; rerun with --write"]
    return []


CHECKS = {"a": check_a, "b": check_b, "c": check_c}


def main() -> int:
    name = sys.argv[1]
    option = HERE / name
    errors = common(option) + CHECKS[name](option)
    for error in errors:
        print(f"FAIL {name}: {error}")
    if not errors:
        print(f"ok {name}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
