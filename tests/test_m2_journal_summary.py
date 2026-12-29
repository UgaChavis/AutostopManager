from datetime import datetime, UTC
import importlib.util
import json
from pathlib import Path
from uuid import UUID

from jsonschema import Draft202012Validator
import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("m2_journal_summary", ROOT / "scripts/m2-journal.py")
assert SPEC and SPEC.loader
journal = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(journal)


def synthetic_record(git_sha=None):
    return {
        "id": str(UUID(int=1)),
        "task": "synthetic",
        "before": "synthetic",
        "actions": "synthetic",
        "checks": "synthetic",
        "result": "synthetic",
        "git_sha": git_sha,
        "release_required": False,
        "state": "synthetic source ready; release pending",
    }


@pytest.mark.parametrize(
    ("git_sha", "accepted"),
    [
        (None, True),
        ("0" * 40, True),
        ("0123456789abcdef" * 2 + "01234567", True),
        (int("1" * 40), False),
        (True, False),
        (1.0, False),
        ({"sha": "a" * 40}, False),
        (["a" * 40], False),
        ("", False),
        ("a" * 39, False),
        ("a" * 41, False),
        ("A" * 40, False),
        ("g" * 40, False),
        ("a" * 40 + "\n", False),
    ],
)
def test_sha_type_and_format_agree_with_documented_schema(git_sha, accepted):
    schema = json.loads((ROOT / "docs/agent/references/m2-journal-record.schema.json").read_text())
    record = synthetic_record(git_sha)
    assert Draft202012Validator(schema).is_valid(record) is accepted
    if accepted:
        journal.validate(record)
    else:
        with pytest.raises(ValueError, match=r"^journal_record_sha$"):
            journal.validate(record)


def test_invalid_append_does_not_create_journal_parent(tmp_path):
    root = tmp_path / "missing-parent" / "M2"
    with pytest.raises(ValueError, match=r"^journal_record_sha$"):
        journal.run(root, synthetic_record(int("1" * 40)), datetime(2026, 10, 1, tzinfo=UTC))
    assert not root.parent.exists()


def test_invalid_append_does_not_recover_or_change_existing_pending(tmp_path):
    root = tmp_path / "M2"
    root.mkdir()
    pending = root / ".pending-record.json"
    pending.write_text(json.dumps({**synthetic_record(), "at": "2026-10-01T00:00:00+00:00"}))
    (root / "current-state.md").write_text("existing technical state")
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    with pytest.raises(ValueError, match=r"^journal_record_sha$"):
        journal.run(root, synthetic_record("A" * 40), datetime(2026, 10, 1, tzinfo=UTC))
    assert {path.name: path.read_bytes() for path in root.iterdir()} == before


def test_numeric_pending_is_rejected_without_rewriting_history(tmp_path):
    pending = tmp_path / ".pending-record.json"
    pending.write_text(json.dumps({**synthetic_record(int("1" * 40)), "at": "2026-10-01T00:00:00+00:00"}))
    (tmp_path / "current-state.md").write_text("existing technical state")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    with pytest.raises(ValueError, match=r"^journal_record_sha$"):
        journal.recover(tmp_path)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


def test_weekly_summary_is_bounded_but_statistics_cover_all_records(tmp_path):
    at = datetime(2026, 10, 1, tzinfo=UTC)
    for i in range(14):
        record = {
            "id": str(UUID(int=i + 1)),
            "task": "synthetic",
            "before": "synthetic",
            "actions": "synthetic",
            "checks": "synthetic",
            "result": f"item-{i:02}: " + ("technical\n" * 140),
            "git_sha": "a" * 40,
            "release_required": i % 2 == 0,
            "state": "synthetic source ready; release pending",
        }
        report = journal.run(tmp_path, record, at)
    assert report == {"week": "2026-W40", "entries": 14, "commits": 1, "release_records": 7}
    summary = (tmp_path / "summaries/2026-W40.md").read_text()
    assert "14 результатов, 1 коммитов, 7 записей" in summary
    assert "item-00" not in summary and "item-13" in summary
    assert summary.count("\n- ") == 10
    assert len(summary) < 4000
    assert len(journal.records(tmp_path / "journal/2026-W40.md")) == 14


def test_summary_keeps_release_flags_as_history_after_completed_release(tmp_path):
    record = {
        "id": str(UUID(int=1)),
        "task": "synthetic source change",
        "before": "synthetic baseline",
        "actions": "synthetic commit",
        "checks": "synthetic checks passed",
        "result": "source ready",
        "git_sha": "a" * 40,
        "release_required": True,
        "state": "synthetic release pending",
    }
    at = datetime(2026, 10, 1, tzinfo=UTC)
    journal.run(tmp_path, record, at)
    completed = {
        **record,
        "id": str(UUID(int=2)),
        "release_required": False,
        "result": "installed revision independently verified",
        "state": "synthetic release completed; no pending release",
    }
    report = journal.run(tmp_path, completed, at)
    summary = (tmp_path / "summaries/2026-W40.md").read_text()
    assert report["release_records"] == 1
    assert "1 записей с отметкой о необходимости выпуска" in summary
    assert "требуют выпуска" not in summary
    assert completed["state"] in (tmp_path / "current-state.md").read_text()


def test_one_append_reads_each_prior_week_once_and_publishes_one_summary(tmp_path, monkeypatch):
    october = datetime(2026, 10, 1, tzinfo=UTC)
    december = datetime(2026, 12, 1, tzinfo=UTC)
    journal.run(tmp_path, synthetic_record(), october)
    old = tmp_path / "journal/2026-W40.md"
    old_data = old.read_bytes()
    reads = []
    writes = []
    records = journal.records
    atomic_write = journal.atomic_write

    def count_read(path):
        reads.append(path)
        return records(path)

    def count_write(path, data):
        writes.append(path)
        atomic_write(path, data)

    monkeypatch.setattr(journal, "records", count_read)
    monkeypatch.setattr(journal, "atomic_write", count_write)
    new = {**synthetic_record(), "id": str(UUID(int=2)), "state": "updated"}
    report = journal.run(tmp_path, new, december)
    assert report == {"week": "2026-W49", "entries": 1, "commits": 0, "release_records": 0}
    assert old.read_bytes() == old_data
    assert reads.count(old) == 1
    assert writes.count(tmp_path / "journal/INDEX.md") == 1
    assert writes.count(tmp_path / "summaries/2026-W49.md") == 1
    assert "2026-W49.md" in (tmp_path / "journal/INDEX.md").read_text()


def test_unreadable_old_record_still_blocks_append_before_writes(tmp_path):
    journal.run(tmp_path, synthetic_record(), datetime(2026, 10, 1, tzinfo=UTC))
    old = tmp_path / "journal/2026-W40.md"
    old.write_text(old.read_text() + "\n```m2-record\n{\n```\n")
    before = (tmp_path / "current-state.md").read_bytes()
    new = {**synthetic_record(), "id": str(UUID(int=2)), "state": "updated"}
    with pytest.raises(json.JSONDecodeError):
        journal.run(tmp_path, new, datetime(2026, 12, 1, tzinfo=UTC))
    assert (tmp_path / "current-state.md").read_bytes() == before
    assert not (tmp_path / ".pending-record.json").exists()
    assert not journal.records(tmp_path / "journal/2026-W49.md")


def test_failed_summary_publication_recovers_once_before_next_week(tmp_path, monkeypatch):
    october = datetime(2026, 10, 1, tzinfo=UTC)
    december = datetime(2026, 12, 1, tzinfo=UTC)
    publish = journal.atomic_write

    def fail_summary(path, text):
        if path.parent.name == "summaries":
            raise OSError("interrupted")
        publish(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(journal, "atomic_write", fail_summary)
        with pytest.raises(OSError, match="interrupted"):
            journal.run(tmp_path, synthetic_record(), october)
    assert (tmp_path / ".pending-record.json").is_file()
    result = journal.run(tmp_path, None, december)
    assert result == {"week": "2026-W49", "entries": 0, "commits": 0, "release_records": 0}
    assert not (tmp_path / ".pending-record.json").exists()
    assert len(journal.records(tmp_path / "journal/2026-W40.md")) == 1
    assert "synthetic" in (tmp_path / "summaries/2026-W40.md").read_text()
    assert "summaries/2026-W40.md" in (tmp_path / "journal/INDEX.md").read_text()


@pytest.mark.parametrize("changed_week", ["2026-W40", "2026-W49"])
def test_summary_publish_rechecks_replaced_week(tmp_path, monkeypatch, changed_week):
    october = datetime(2026, 10, 1, tzinfo=UTC)
    december = datetime(2026, 12, 1, tzinfo=UTC)
    journal.run(tmp_path, synthetic_record(), october)
    changed = tmp_path / "journal" / (changed_week + ".md")
    original = tmp_path / "saved.md"
    publish = journal.atomic_write

    def swap_after_summary(path, data):
        publish(path, data)
        if path.parent.name == "summaries":
            changed.replace(original)
            changed.symlink_to(original)

    with monkeypatch.context() as patch:
        patch.setattr(journal, "atomic_write", swap_after_summary)
        with pytest.raises(ValueError, match="journal_symlink"):
            journal.run(tmp_path, {**synthetic_record(), "id": str(UUID(int=2))}, december)
    assert (tmp_path / ".pending-record.json").exists()
    changed.unlink()
    original.replace(changed)
    assert journal.run(tmp_path, None, december)["entries"] == 1
    assert not (tmp_path / ".pending-record.json").exists()
    assert len(journal.records(tmp_path / "journal/2026-W40.md")) == 1
