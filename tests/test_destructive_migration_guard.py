import importlib.machinery
import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-destructive-migrations"
_loader = importlib.machinery.SourceFileLoader("check_destructive_migrations", str(SCRIPT))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
guard = importlib.util.module_from_spec(_spec)
sys.modules[_loader.name] = guard
_loader.exec_module(guard)


def diff_for(path: str, *added: str) -> str:
    body = "\n".join(f"+{line}" for line in added)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,0 +10,{len(added)} @@\n{body}\n"


def rules(diff: str) -> list[str]:
    return [f.rule for f in guard.scan_diff(diff)]


def test_additive_schema_passes():
    diff = diff_for(
        "homelab/notification_ledger.py",
        "CREATE TABLE IF NOT EXISTS notification_feedback (id INTEGER PRIMARY KEY)",
        "ALTER TABLE notifications ADD COLUMN feedback_id INTEGER",
        "CREATE INDEX IF NOT EXISTS idx_feedback ON notification_feedback (id)",
    )
    assert rules(diff) == []


def test_each_destructive_statement_is_flagged():
    diff = diff_for(
        "homelab/notification_ledger.py",
        "DROP TABLE notifications",
        "ALTER TABLE notifications DROP COLUMN body",
        "ALTER TABLE notifications RENAME TO old_notifications",
        "ALTER TABLE notifications RENAME COLUMN body TO text",
        "ALTER TABLE t ALTER COLUMN body TYPE varchar(10)",
        "TRUNCATE TABLE notifications",
        "DELETE FROM notifications WHERE id < 5",
    )
    assert rules(diff) == [
        "DROP",
        "DROP",
        "RENAME",
        "RENAME",
        "ALTER COLUMN TYPE",
        "TRUNCATE",
        "DELETE FROM",
    ]


def test_lowercase_and_sql_files_are_flagged():
    assert rules(diff_for("migrations/002.sql", "drop index idx_old;")) == ["DROP"]


def test_findings_carry_the_new_line_number():
    (finding,) = guard.scan_diff(diff_for("homelab/x.py", "pass", "DROP TABLE t"))
    assert (finding.path, finding.line) == ("homelab/x.py", 11)


def test_tests_docs_and_deleted_files_are_ignored():
    assert rules(diff_for("tests/test_x.py", "DROP TABLE t")) == []
    assert rules(diff_for("README.md", "DROP TABLE t")) == []
    deleted = "--- a/homelab/x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-DROP TABLE t\n"
    assert rules(deleted) == []


def test_removed_lines_are_ignored():
    diff = "--- a/homelab/x.py\n+++ b/homelab/x.py\n@@ -3 +3 @@\n-DROP TABLE t\n+CREATE TABLE t (id INTEGER)\n"
    assert rules(diff) == []


def test_main_fails_without_label_and_passes_with_it(monkeypatch, capsys):
    monkeypatch.setattr(guard, "git_diff", lambda base, head: diff_for("homelab/x.py", "DROP TABLE t"))
    assert guard.main(["--base", "origin/main"]) == 1
    assert "major tier" in capsys.readouterr().out
    assert guard.main(["--base", "origin/main", "--approved"]) == 0
