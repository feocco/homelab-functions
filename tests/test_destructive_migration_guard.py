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


def test_finding_identity_ignores_line_numbers():
    first = guard.scan_diff(diff_for("homelab/x.py", "pass", "DROP TABLE t"))[0]
    shifted = "--- a/homelab/x.py\n+++ b/homelab/x.py\n@@ -20,0 +40,1 @@\n+DROP TABLE t\n"
    second = guard.scan_diff(shifted)[0]
    assert guard.finding_identity(first) == guard.finding_identity(second)
    assert first.line != second.line


def test_non_destructive_push_keeps_approval():
    approved = diff_for("homelab/x.py", "DROP TABLE t")
    current = diff_for("homelab/x.py", "DROP TABLE t", "x = 1")
    assert guard.approval_is_valid(approved, current)
    assert guard.new_destructive_findings(guard.scan_diff(approved), guard.scan_diff(current)) == []


def test_new_destructive_line_invalidates_approval():
    approved = diff_for("homelab/x.py", "DROP TABLE t")
    current = diff_for("homelab/x.py", "DROP TABLE t", "DELETE FROM t")
    added = guard.new_destructive_findings(guard.scan_diff(approved), guard.scan_diff(current))
    assert [item.rule for item in added] == ["DELETE FROM"]
    assert not guard.approval_is_valid(approved, current)


def test_removing_a_destructive_line_keeps_approval():
    approved = diff_for("homelab/x.py", "DROP TABLE t", "DELETE FROM t")
    current = diff_for("homelab/x.py", "DROP TABLE t")
    assert guard.approval_is_valid(approved, current)


def test_replacing_a_destructive_line_invalidates_approval():
    approved = diff_for("homelab/x.py", "DROP TABLE t")
    current = diff_for("homelab/x.py", "DROP TABLE other")
    assert not guard.approval_is_valid(approved, current)


def test_approval_status_is_valid_when_only_non_destructive_code_changes(monkeypatch, capsys):
    def fake_diff(base, head):
        if head == "approval":
            return diff_for("homelab/x.py", "DROP TABLE t")
        return diff_for("homelab/x.py", "DROP TABLE t", "x = 1")

    monkeypatch.setattr(guard, "git_diff", fake_diff)
    assert (
        guard.main(
            [
                "--base",
                "origin/main",
                "--head",
                "HEAD",
                "--approval-head",
                "approval",
                "--approval-status",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out.splitlines()[0] == "valid"


def test_approval_status_is_stale_when_a_new_destructive_line_is_added(monkeypatch, capsys):
    def fake_diff(base, head):
        if head == "approval":
            return diff_for("homelab/x.py", "DROP TABLE t")
        return diff_for("homelab/x.py", "DROP TABLE t", "DELETE FROM t")

    monkeypatch.setattr(guard, "git_diff", fake_diff)
    assert (
        guard.main(
            [
                "--base",
                "origin/main",
                "--head",
                "HEAD",
                "--approval-head",
                "approval",
                "--approval-status",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "stale"
    assert any(line.startswith("new:") and "DELETE FROM" in line for line in out)


def test_approval_status_is_stale_without_a_bound_sha(capsys):
    assert guard.main(["--base", "origin/main", "--approval-status"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "stale"


def test_guard_ignores_stale_approved_flag_when_new_lines_appear(monkeypatch, capsys):
    def fake_diff(base, head):
        if head == "approval":
            return diff_for("homelab/x.py", "DROP TABLE t")
        return diff_for("homelab/x.py", "DROP TABLE t", "DELETE FROM t")

    monkeypatch.setattr(guard, "git_diff", fake_diff)
    assert (
        guard.main(
            [
                "--base",
                "origin/main",
                "--head",
                "HEAD",
                "--approval-head",
                "approval",
                "--approved",
            ]
        )
        == 1
    )
    assert "new destructive" in capsys.readouterr().out


def test_guard_honors_approval_after_a_non_destructive_push(monkeypatch, capsys):
    def fake_diff(base, head):
        if head == "approval":
            return diff_for("homelab/x.py", "DROP TABLE t")
        return diff_for("homelab/x.py", "DROP TABLE t", "x = 1")

    monkeypatch.setattr(guard, "git_diff", fake_diff)
    assert (
        guard.main(
            [
                "--base",
                "origin/main",
                "--head",
                "HEAD",
                "--approval-head",
                "approval",
                "--approved",
            ]
        )
        == 0
    )
    assert "allowed by the approval label" in capsys.readouterr().out


def test_approval_comment_round_trip():
    body = guard.format_approval_comment("abc1234def")
    assert "eng-gates-destructive-approval" in body
    assert guard.parse_approval_sha(body) == "abc1234def"
    assert guard.parse_approval_sha("no marker") is None
    stacked = body + "\n" + guard.format_approval_comment("9999999aaa")
    assert guard.parse_approval_sha(stacked) == "9999999aaa"


def test_workflow_clears_the_label_only_when_new_destructive_lines_appear():
    workflow = (SCRIPT.parents[1] / ".github" / "workflows" / "migration-guard.yml").read_text()
    assert "github.event.action != 'synchronize'" not in workflow
    assert "--approval-status" in workflow
    assert "--approval-head" in workflow
    assert "--format-approval-comment" in workflow
    assert "--remove-label" in workflow
    assert "steps.approval.outputs.approved" in workflow
    assert "clear-stale-approval:" not in workflow
    assert "Bind or re-check the approval label" in workflow
