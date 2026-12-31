import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from autostop_manager import cli, diagnostics
from autostop_manager.storage import StoreState


def test_read_only_summary_groups_only_fixed_categories(tmp_path):
    path = tmp_path / "manager-#.sqlite3"
    StoreState(path).initialize()
    now = datetime(2026, 12, 12, tzinfo=UTC)
    with closing(sqlite3.connect(path)) as writer:
        for n, (workflow, status, days) in enumerate(
            [
                ("raw:store_owner_api", "compensating", 32),
                ("raw:api:/api/change_feed/ack", "executing", 30),
                ("store_quote_conductor", "external_wait", 1),
                ("private-identifier", "executing", -1),
                ("private-identifier", "completed", 50),
                ("store_quote_conductor", "external_wait", 3),
            ],
            start=1,
        ):
            stamp = (now - timedelta(days=days)).isoformat()
            writer.execute(
                "INSERT INTO manager_runs(id,workflow_id,status,started_at,updated_at,query) VALUES(?,?,?,?,?,?)",
                (n, workflow, status, stamp, stamp, "private-request"),
            )
        writer.execute(
            "INSERT INTO manager_run_external_steps(run_id,step_id,connector,action,created_at,updated_at)"
            " VALUES(3,'private-value','private-value','private-value','unknown','unknown')"
        )
        writer.executemany(
            "INSERT INTO manager_run_external_steps(run_id,step_id,connector,action,status,created_at,updated_at)"
            " VALUES(?,?,'private-connector','private-action',?,'unknown','unknown')",
            [
                (3, "private-wait", "pending"),
                (3, "private-finished", "completed"),
                (5, "private-stale", "pending"),
                (6, "private-wait", "pending"),
            ],
        )
        writer.execute(
            "INSERT INTO store_checkpoints(stream,last_attempt_status,updated_at) VALUES('store_digest','pending',?)",
            (now.isoformat(),),
        )
        writer.commit()
        writer.execute("UPDATE manager_runs SET status='completed'")
        actual = diagnostics.workflow_summary_counts(path, now=now)
        assert actual["ok"] and "private" not in json.dumps(actual)
        assert {(r["kind"], r["age_bucket"], r["pending_step"]) for r in actual["groups"]} == {
            ("release_smoke", "at_least_30_days", 0),
            ("owner", "at_least_30_days", 0),
            ("other", "unknown", 0),
            ("quote", "day_to_week", 1),
            ("store_checkpoint", "under_day", 0),
        }
        assert sum(row["total"] for row in actual["groups"]) == 6
        assert sum(row["pending_steps"] for row in actual["groups"]) == 3
        (quote,) = [row for row in actual["groups"] if row["kind"] == "quote"]
        assert (quote["total"], quote["pending_steps"]) == (2, 3)
        writer.rollback()
        assert writer.execute("SELECT count(*) FROM manager_runs WHERE status='completed'").fetchone()[0] == 1


def test_summary_does_not_initialize_missing_state_or_enter_project_scope(tmp_path):
    path = tmp_path / "missing.sqlite3"
    assert not diagnostics.workflow_summary_counts(path)["ok"]
    assert not path.exists()
    assert cli.build_parser().parse_args(["doctor", "--workflow-summary"]).workflow_summary
    assert not diagnostics.diagnose(workflow_summary=True, check_external_links=False)["ok"]


def test_cli_workflow_counts_are_an_explicit_local_read(tmp_path, monkeypatch, capsys):
    path = tmp_path / "manager.sqlite3"
    StoreState(path).initialize()
    monkeypatch.setenv("AUTOSTOP_MANAGER_DB", str(path))
    monkeypatch.setattr(diagnostics, "audit_documentation", lambda: {"ok": True})
    assert cli.main(["doctor", "--workflow-summary"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["checks"]["workflows"] == {"ok": True, "groups": []}
    assert cli.main(["doctor"]) == 0
    assert "workflows" not in json.loads(capsys.readouterr().out)["checks"]
