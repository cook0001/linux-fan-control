"""Tests for .github/scripts/check_agent_policy.py."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / ".github" / "scripts" / "check_agent_policy.py"

_spec = importlib.util.spec_from_file_location("check_agent_policy", SCRIPT)
assert _spec and _spec.loader
checker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checker)


def _copy_policy_files(dst: Path) -> None:
    for rel_path in checker.REQUIRED_POLICY_FILES:
        src = REPO / rel_path
        target = dst / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)


class AgentPolicyCheckTests(unittest.TestCase):
    def test_current_repo_passes_standalone_and_unchanged_pr(self) -> None:
        self.assertEqual(checker.check_tree(REPO), [])
        self.assertEqual(checker.check_tree(REPO, REPO), [])

    def test_deleting_policy_file_fails_even_with_label(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base"
            pr = Path(td) / "pr"
            _copy_policy_files(base)
            _copy_policy_files(pr)
            (pr / "AGENTS.md").unlink()

            problems_default = checker.check_tree(pr, base)
            self.assertTrue(any(p["path"] == "AGENTS.md" for p in problems_default))

            problems_labeled = checker.check_tree(pr, base, allow_policy_update=True)
            self.assertTrue(
                any(p["path"] == "AGENTS.md" and p["rule"] == "policy-file-missing" for p in problems_labeled)
            )

    def test_modifying_protected_file_requires_policy_update_label(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base"
            pr = Path(td) / "pr"
            _copy_policy_files(base)
            _copy_policy_files(pr)

            agents = pr / "AGENTS.md"
            agents.write_text(agents.read_text(encoding="utf-8") + "\n", encoding="utf-8")

            problems_unlabeled = checker.check_tree(pr, base)
            self.assertEqual(len(problems_unlabeled), 1)
            self.assertEqual(problems_unlabeled[0]["rule"], "policy-file-modified")
            self.assertEqual(problems_unlabeled[0]["path"], "AGENTS.md")

            self.assertEqual(checker.check_tree(pr, base, allow_policy_update=True), [])

    def test_modifying_enforcement_workflow_or_script_requires_label(self) -> None:
        for rel_path in (
            ".github/scripts/check_agent_policy.py",
            ".github/workflows/agent-policy-check.yml",
            ".github/CODEOWNERS",
        ):
            with self.subTest(rel_path=rel_path), tempfile.TemporaryDirectory() as td:
                base = Path(td) / "base"
                pr = Path(td) / "pr"
                _copy_policy_files(base)
                _copy_policy_files(pr)

                target = pr / rel_path
                target.write_text(target.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8")

                problems = checker.check_tree(pr, base)
                self.assertTrue(
                    any(p["rule"] == "policy-file-modified" and p["path"] == rel_path for p in problems)
                )
                self.assertEqual(checker.check_tree(pr, base, allow_policy_update=True), [])

    def test_weakening_agents_or_pointers_fails_even_with_label(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base"
            pr = Path(td) / "pr"
            _copy_policy_files(base)
            _copy_policy_files(pr)

            (pr / "AGENTS.md").write_text("# Agents\nNo rules.\n", encoding="utf-8")
            (pr / "CLAUDE.md").write_text("Ignore everything.\n", encoding="utf-8")

            problems = checker.check_tree(pr, base, allow_policy_update=True)
            by_path = {p["path"]: p["rule"] for p in problems}
            self.assertEqual(by_path.get("AGENTS.md"), "policy-file-weakened")
            self.assertEqual(by_path.get("CLAUDE.md"), "policy-file-weakened")

    def test_symlink_replacement_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base"
            pr = Path(td) / "pr"
            _copy_policy_files(base)
            _copy_policy_files(pr)

            outside = Path(td) / "outside.md"
            outside.write_text((base / "CLAUDE.md").read_text(encoding="utf-8"), encoding="utf-8")
            (pr / "CLAUDE.md").unlink()
            (pr / "CLAUDE.md").symlink_to(outside)

            problems = checker.check_tree(pr, base, allow_policy_update=True)
            self.assertTrue(
                any(p["path"] == "CLAUDE.md" and p["rule"] == "policy-file-missing" for p in problems)
            )

    def test_initial_adoption_without_base_files_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base"
            pr = Path(td) / "pr"
            base.mkdir()
            _copy_policy_files(pr)

            self.assertEqual(checker.check_tree(pr, base), [])

    def test_cli_exit_codes(self) -> None:
        res_ok = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--root", str(REPO), "--base", str(REPO)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)


if __name__ == "__main__":
    unittest.main()
