import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-destructive-migrations"
_loader = importlib.machinery.SourceFileLoader("check_destructive_migrations", str(SCRIPT))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
assert _spec is not None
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
        "connection.executescript(",
        '    """',
        "    CREATE TABLE IF NOT EXISTS notification_feedback (id INTEGER PRIMARY KEY);",
        "    ALTER TABLE notifications ADD COLUMN feedback_id INTEGER;",
        "    CREATE INDEX IF NOT EXISTS idx_feedback ON notification_feedback (id);",
        "    UPDATE notifications SET feedback_id = 0 WHERE feedback_id IS NULL;",
        '    """',
        ")",
    )
    assert rules(diff) == []


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        ("DROP TABLE notifications", "DROP"),
        ("DROP TABLE IF EXISTS notifications", "DROP"),
        ("ALTER TABLE notifications DROP COLUMN body", "DROP"),
        ("drop index idx_old;", "DROP"),
        ("ALTER TABLE notifications RENAME TO old_notifications", "RENAME"),
        ("ALTER TABLE notifications RENAME COLUMN body TO text", "RENAME"),
        ("ALTER TABLE t ALTER COLUMN body TYPE varchar(10)", "ALTER COLUMN TYPE"),
        ("TRUNCATE TABLE notifications", "TRUNCATE"),
        ("DELETE FROM notifications WHERE id < 5", "DELETE FROM"),
        ("INSERT OR REPLACE INTO notifications VALUES (?)", "INSERT OR REPLACE"),
        ("REPLACE INTO notifications VALUES (?)", "REPLACE INTO"),
        ('connection.execute("UPDATE notifications SET body = ?", (b,))', "UPDATE without WHERE"),
        ("op.drop_table('notifications')", "ORM DROP"),
        ("op.drop_column('notifications', 'body')", "ORM DROP"),
        ("Notification.__table__.drop(engine)", "ORM DROP"),
    ],
)
def test_each_destructive_statement_is_flagged(line, rule):
    assert rules(diff_for("homelab/notification_ledger.py", line)) == [rule]


def test_retention_delete_in_runtime_code_trips_on_purpose():
    line = 'connection.execute("DELETE FROM notifications WHERE created_at < ?", (cutoff,))'
    assert rules(diff_for("homelab/notification_ledger.py", line)) == ["DELETE FROM"]


def test_sql_split_across_lines_in_executescript_is_flagged():
    diff = diff_for(
        "homelab/pebble.py",
        "connection.executescript(",
        '    """',
        "    DROP",
        "        TABLE events;",
        '    """',
        ")",
    )
    (finding,) = guard.scan_diff(diff)
    assert (finding.rule, finding.line) == ("DROP", 12)


def test_update_split_across_lines_without_where_is_flagged():
    diff = diff_for("homelab/x.py", '"""', "UPDATE notifications", "   SET body = ''", '"""')
    assert rules(diff) == ["UPDATE without WHERE"]


def test_update_where_on_next_line_passes():
    diff = diff_for(
        "homelab/x.py", '"""', "UPDATE notifications SET body = ''", "WHERE id = ?", '"""'
    )
    assert rules(diff) == []


@pytest.mark.parametrize(
    "line",
    [
        'connection.execute("DROP " + kind + " " + name)',
        'connection.execute(f"DROP {kind} {name}")',
        'connection.execute("DROP %s %s" % (kind, name))',
    ],
)
def test_string_built_drop_is_flagged(line):
    assert rules(diff_for("homelab/x.py", line)) == ["DROP (string-built)"]


@pytest.mark.parametrize(
    "line",
    [
        "Path(db_path).unlink()",
        "self.ledger_path.unlink(missing_ok=True)",
        "shutil.rmtree(data_dir)",
        "os.remove(sqlite_file)",
    ],
)
def test_data_file_deletes_are_flagged(line):
    assert rules(diff_for("homelab/x.py", line)) == ["data file delete"]


def test_non_data_file_delete_passes():
    assert rules(diff_for("homelab/x.py", "Path(tmp_audio).unlink()")) == []


def test_shell_scripts_are_scanned():
    diff = diff_for(
        "scripts/reset.sh",
        "rm -rf ./data/notifications.sqlite3",
        'sqlite3 "$DB" "DROP TABLE events"',
    )
    assert rules(diff) == ["DROP", "data file delete"]


def test_comment_only_lines_are_ignored():
    diff = diff_for(
        "homelab/x.py", "# never DROP TABLE notifications here", "-- DROP TABLE t", "x = 1"
    )
    assert rules(diff) == []


def test_tests_docs_and_deleted_files_are_ignored():
    assert rules(diff_for("tests/test_x.py", "DROP TABLE t")) == []
    assert rules(diff_for("README.md", "DROP TABLE t")) == []
    deleted = "--- a/homelab/x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-DROP TABLE t\n"
    assert rules(deleted) == []


def test_removed_lines_are_ignored():
    diff = "--- a/homelab/x.py\n+++ b/homelab/x.py\n@@ -3 +3 @@\n-DROP TABLE t\n+CREATE TABLE t (id INTEGER)\n"
    assert rules(diff) == []


def test_findings_carry_the_new_line_number():
    (finding,) = guard.scan_diff(diff_for("homelab/x.py", "pass", "DROP TABLE t"))
    assert (finding.path, finding.line) == ("homelab/x.py", 11)


def test_main_fails_without_label_and_passes_with_it(monkeypatch, capsys):
    monkeypatch.setattr(
        guard, "git_diff", lambda base, head: diff_for("homelab/x.py", "DROP TABLE t")
    )
    assert guard.main(["--base", "origin/main"]) == 1
    assert "major tier" in capsys.readouterr().out
    assert guard.main(["--base", "origin/main", "--approved"]) == 0


def test_workflow_never_honors_a_label_from_before_the_latest_push():
    workflow = (SCRIPT.parents[1] / ".github" / "workflows" / "migration-guard.yml").read_text()
    approved = next(line for line in workflow.splitlines() if line.strip().startswith("APPROVED:"))
    assert "github.event.action != 'synchronize'" in approved
    assert "--remove-label" in workflow
    assert "synchronize" in workflow.split("clear-stale-approval:")[1].split("steps:")[0]
