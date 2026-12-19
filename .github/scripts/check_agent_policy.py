#!/usr/bin/env python3
"""check_agent_policy.py: protect AGENTS.md and related repository policy files in CI.

Checks:
  policy-file-missing     protected agent policy, ownership, and enforcement files
                          must exist as regular non-symlink UTF-8 files.
  policy-file-weakened    required gate and red-line anchors must remain present in
                          AGENTS.md, pointer files must reference AGENTS.md, and
                          CODEOWNERS must retain ownership rules for policy files.
  policy-file-modified    pull requests may not delete or modify protected policy
                          or enforcement files unless a maintainer applies the
                          'policy-update' label.

Usage:
  check_agent_policy.py --root DIR [--base DIR] [--allow-policy-update]

Exit code: 0 = OK, 1 = policy violation found, 2 = check could not run.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REQUIRED_POLICY_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".github/copilot-instructions.md",
    ".github/CODEOWNERS",
    ".github/scripts/check_agent_policy.py",
    ".github/workflows/agent-policy-check.yml",
)

AGENTS_REQUIRED_MARKERS = (
    "Human Verification Gate",
    "Manual Fork & Clone Only",
    "gh api user",
    "repos/cook0001/linux-fan-control/contributors",
    "Hard Red Lines",
    "SO_PEERCRED",
    "NoNewPrivileges=yes",
    "ThermalCtl",
)

POINTER_FILES = (
    "CLAUDE.md",
    ".github/copilot-instructions.md",
)

CODEOWNERS_REQUIRED_MARKERS = (
    "/AGENTS.md",
    "/CLAUDE.md",
    "/.github/",
)


def _has_symlink_component(root: Path, rel_path: str) -> bool:
    current = root
    for part in Path(rel_path).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _read_regular_utf8(root: Path, rel_path: str) -> tuple[str | None, str | None]:
    if _has_symlink_component(root, rel_path):
        return None, "must be a regular file with no symlink path components"
    path = root / rel_path
    if not path.is_file():
        return None, "file is missing"
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root.resolve()):
            return None, "resolved path escapes repository root"
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"unreadable UTF-8 file: {exc}"
    if not text.strip():
        return None, "file is empty"
    return text, None


def _read_bytes_if_present(root: Path, rel_path: str) -> tuple[bool, bytes | None, str | None]:
    if _has_symlink_component(root, rel_path):
        return True, None, "must be a regular file with no symlink path components"
    path = root / rel_path
    if not path.exists():
        return False, None, None
    if not path.is_file():
        return True, None, "must be a regular file"
    try:
        if not path.resolve().is_relative_to(root.resolve()):
            return True, None, "resolved path escapes repository root"
        return True, path.read_bytes(), None
    except OSError as exc:
        return True, None, f"could not read file: {exc}"


def check_tree(
    root: Path,
    base: Path | None = None,
    *,
    allow_policy_update: bool = False,
) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []

    for rel_path in REQUIRED_POLICY_FILES:
        text, err = _read_regular_utf8(root, rel_path)
        if err is not None:
            problems.append({
                "rule": "policy-file-missing",
                "path": rel_path,
                "message": err,
            })
            continue
        assert text is not None

        if rel_path == "AGENTS.md":
            missing = [marker for marker in AGENTS_REQUIRED_MARKERS if marker not in text]
            if missing:
                problems.append({
                    "rule": "policy-file-weakened",
                    "path": rel_path,
                    "message": "missing required policy section/marker(s): " + ", ".join(missing),
                })
        elif rel_path in POINTER_FILES:
            if "AGENTS.md" not in text:
                problems.append({
                    "rule": "policy-file-weakened",
                    "path": rel_path,
                    "message": "must direct agents to AGENTS.md",
                })
        elif rel_path == ".github/CODEOWNERS":
            missing = [marker for marker in CODEOWNERS_REQUIRED_MARKERS if marker not in text]
            if missing:
                problems.append({
                    "rule": "policy-file-weakened",
                    "path": rel_path,
                    "message": "missing required ownership pattern(s): " + ", ".join(missing),
                })

    if base is None:
        return problems

    for rel_path in REQUIRED_POLICY_FILES:
        base_exists, base_bytes, base_err = _read_bytes_if_present(base, rel_path)
        if base_err is not None:
            problems.append({
                "rule": "policy-file-modified",
                "path": rel_path,
                "message": f"base tree error: {base_err}",
            })
            continue
        if not base_exists:
            continue

        head_exists, head_bytes, head_err = _read_bytes_if_present(root, rel_path)
        if head_err is not None:
            problems.append({
                "rule": "policy-file-modified",
                "path": rel_path,
                "message": head_err,
            })
            continue
        if not head_exists:
            problems.append({
                "rule": "policy-file-modified",
                "path": rel_path,
                "message": "protected policy/enforcement file was deleted in pull request",
            })
            continue
        if head_bytes != base_bytes and not allow_policy_update:
            problems.append({
                "rule": "policy-file-modified",
                "path": rel_path,
                "message": (
                    "protected policy/enforcement file was modified without the maintainer-only "
                    "'policy-update' PR label"
                ),
            })

    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Checkout to inspect")
    parser.add_argument("--base", type=Path, default=None, help="Trusted base checkout for PR diff check")
    parser.add_argument(
        "--allow-policy-update",
        action="store_true",
        help="Allow non-destructive updates to protected files (set by CI only for maintainer-labeled PRs)",
    )
    args = parser.parse_args()

    root = args.root.resolve()
    if not root.is_dir():
        print(f"::error::{root} is not a directory", file=sys.stderr)
        return 2

    base: Path | None = None
    if args.base is not None:
        base = args.base.resolve()
        if not base.is_dir():
            print(f"::error::{base} is not a directory", file=sys.stderr)
            return 2

    problems = check_tree(root, base, allow_policy_update=args.allow_policy_update)
    if problems:
        for problem in problems:
            print(f"PROBLEM [{problem['rule']}] {problem['path']}: {problem['message']}")
        return 1

    print("OK - agent policy and enforcement files are intact")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
