"""Rotate M2 journals and recover an interrupted technical record transaction."""

from __future__ import annotations

import argparse
from datetime import datetime, UTC
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import UUID

ROOT = Path("/var/lib/autostop-manager/roles/M2")
TEXT_FIELDS = ("task", "before", "actions", "checks", "result", "state")
FIELDS = {"id", "git_sha", "release_required", *TEXT_FIELDS}
# Consume whole JSON lines before checking the next closing fence.
RECORD = re.compile(r"^```m2-record\n(.*(?:\n.*)*?)\n```$", re.M)
SUMMARY_LIMIT = 10
SUMMARY_RESULT_CHARS = 300


def atomic_write(path, text):
    if path.is_symlink():
        raise ValueError("journal_symlink")
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate(record):
    if set(record) != FIELDS:
        raise ValueError("journal_record_fields")
    UUID(record["id"])
    for field in TEXT_FIELDS:
        text = record[field]
        if not isinstance(text, str) or not text.strip() or len(text) > (8000 if field == "state" else 2000):
            raise ValueError("journal_record_text")
        if "\x00" in text or "```m2-record" in text:
            raise ValueError("journal_record_text")
        try:
            text.encode("utf-8", errors="strict")
        except UnicodeEncodeError as error:
            raise ValueError("journal_record_text") from error
    sha = record["git_sha"]
    if sha is not None and (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)):
        raise ValueError("journal_record_sha")
    if type(record["release_required"]) is not bool:
        raise ValueError("journal_record_release")


def validate_state_precondition(token, record):
    if token is None:
        return
    if not isinstance(token, str) or (token != "absent" and re.fullmatch(r"[0-9a-f]{64}", token) is None):
        raise ValueError("journal_state_precondition_invalid")
    if record is None:
        raise ValueError("journal_state_precondition_requires_record")


def check_state_precondition(root, token):
    path = root / "current-state.md"
    if path.is_symlink():
        raise ValueError("journal_symlink")
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        current = "absent"
    else:
        current = hashlib.sha256(content).hexdigest()
    if current != token:
        raise ValueError("journal_state_conflict")


def week_for(at):
    if at.tzinfo is None:
        raise ValueError("journal_utc_required")
    year, week, _day = at.astimezone(UTC).isocalendar()
    return f"{year}-W{week:02d}"


def week_paths(root):
    """List numeric week filenames in numeric year/week order, preserving each path."""
    paths = []
    for path in (root / "journal").glob("*.md"):
        match = re.fullmatch(r"([0-9]{1,4})-W([0-9]{2})\.md", path.name)
        if match:
            paths.append((int(match[1]), int(match[2]), path.name, path))
    return [path for _year, _week, _name, path in sorted(paths)]


def ensure_week(root, week):
    for directory in (root, root / "journal", root / "summaries"):
        if directory.is_symlink():
            raise ValueError("journal_symlink")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "journal" / (week + ".md")
    if path.is_symlink():
        raise ValueError("journal_symlink")
    if not path.exists():
        atomic_write(path, f"# M2 — журнал {week}\n\nДаты UTC. Только технические сведения.\n")
    return path


def records(path):
    if path.is_symlink():
        raise ValueError("journal_symlink")
    return [json.loads(block) for block in RECORD.findall(path.read_text(encoding="utf-8"))]


def canonical_record(record):
    """Compare UUID aliases without changing the stored record spelling."""
    return {**record, "id": str(UUID(record["id"]))}


def write_state(root, state):
    atomic_write(root / "current-state.md", "# M2 — текущее состояние\n\n" + state.strip() + "\n")


def restore_missing_state(root):
    if (root / "current-state.md").exists():
        return
    for path in reversed(week_paths(root)):
        entries = records(path)
        if entries:
            record = {key: value for key, value in entries[-1].items() if key != "at"}
            validate(record)
            write_state(root, record["state"])
            return


def week_stamp(path):
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


def scan_history(root, record_id):
    matches = []
    scanned = {}
    for path in week_paths(root):
        stamp = week_stamp(path)
        entries = records(path)
        scanned[path] = stamp, bool(entries)
        matches.extend(entry for entry in entries if str(UUID(entry["id"])) == record_id)
    return matches, scanned


def publish_pointers(root, week, *, scanned=None):
    path = ensure_week(root, week)
    stamp = week_stamp(path)
    entries = records(path)
    commits = {entry["git_sha"] for entry in entries if entry["git_sha"]}
    release_records = sum(entry["release_required"] for entry in entries)
    results = (
        "\n".join(
            f"- {entry['at']}: {' '.join(entry['result'].split())[:SUMMARY_RESULT_CHARS]}"
            for entry in entries[-SUMMARY_LIMIT:]
        )
        or "Записей пока нет."
    )
    atomic_write(
        root / "summaries" / (week + ".md"),
        f"# M2 — сводка {week}\n\nПо записям недели: {len(entries)} результатов, {len(commits)} коммитов, "
        f"{release_records} записей с отметкой о необходимости выпуска.\n\nПоследние {SUMMARY_LIMIT} результатов; полные записи — "
        f"[в журнале](../journal/{week}.md).\n\n{results}\n",
    )
    paths = week_paths(root)
    history = "\n".join(f"- [{p.stem}]({p.name})" for p in paths)
    # The UUID check already parsed the history under this lock. Reuse only
    # the presence of records in unchanged weeks, never their contents.
    known = dict(scanned or {})
    known[path] = stamp, bool(entries)
    completed = []
    for other in paths:
        previous, has_entries = known.get(other, (None, False))
        if previous != week_stamp(other):
            has_entries = bool(records(other))
        if has_entries:
            completed.append(other.stem)
    latest = completed[-1] if completed else week
    atomic_write(
        root / "journal/INDEX.md",
        f"# M2 — индекс\n\n[Текущее состояние](../current-state.md)\n\n"
        f"Текущая ISO-неделя UTC: [{week}]({week}.md). "
        f"[Сводка недели](../summaries/{week}.md); [последняя сводка с результатами](../summaries/{latest}.md).\n\n## История\n\n{history}\n",
    )
    return {"week": week, "entries": len(entries), "commits": len(commits), "release_records": release_records}


def recover(root, *, scanned=None):
    pending = root / ".pending-record.json"
    if pending.is_symlink():
        raise ValueError("journal_symlink")
    if not pending.exists():
        return None
    payload = json.loads(pending.read_text(encoding="utf-8"))
    record = {key: value for key, value in payload.items() if key != "at"}
    validate(record)
    week = week_for(datetime.fromisoformat(payload["at"]))
    path = ensure_week(root, week)
    normalized = canonical_record(payload)
    existing = [entry for entry in records(path) if str(UUID(entry["id"])) == normalized["id"]]
    if any(canonical_record(entry) != normalized for entry in existing):
        raise ValueError("journal_record_conflict")
    if not existing:
        block = (
            "\n## "
            + payload["at"]
            + "\n\n```m2-record\n"
            + json.dumps(payload, ensure_ascii=False, indent=2)
            + "\n```\n"
        )
        atomic_write(path, path.read_text(encoding="utf-8").rstrip() + "\n" + block)
    write_state(root, record["state"])
    report = publish_pointers(root, week, scanned=scanned)
    pending.unlink()
    return report


def run(root=ROOT, record=None, at=None, *, expected_state_sha256=None):
    validate_state_precondition(expected_state_sha256, record)
    if record is not None:
        validate(record)
    at = at or datetime.now(UTC)
    week = week_for(at)
    if root.is_symlink():
        raise ValueError("journal_symlink")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = root / ".journal.lock"
    if lock.is_symlink():
        raise ValueError("journal_symlink")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        ensure_week(root, week)
        recover(root)
        restore_missing_state(root)
        if record is not None:
            normalized = canonical_record(record)
            existing, scanned = scan_history(root, normalized["id"])
            if existing:
                if any(
                    canonical_record({k: v for k, v in entry.items() if k != "at"}) != normalized for entry in existing
                ):
                    raise ValueError("journal_record_conflict")
            else:
                if expected_state_sha256 is not None:
                    check_state_precondition(root, expected_state_sha256)
                payload = {**record, "at": at.astimezone(UTC).isoformat()}
                atomic_write(root / ".pending-record.json", json.dumps(payload, ensure_ascii=False))
                report = recover(root, scanned=scanned)
                if report is not None:
                    return report
        if not (root / "current-state.md").exists():
            write_state(root, "Нужна первая техническая проверка.")
        return publish_pointers(root, week)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("start", "append"))
    parser.add_argument(
        "--record",
        type=Path,
        help="Private JSON with id, task, before, actions, checks, result, git_sha, release_required, state",
    )
    parser.add_argument(
        "--expected-state-sha256",
        help="Expected current-state.md SHA-256 (64 lowercase hex) or absent; append only",
    )
    args = parser.parse_args()
    if (args.operation == "append") != (args.record is not None):
        parser.error("append requires --record; start has no record")
    if args.expected_state_sha256 is not None and args.operation != "append":
        parser.error("--expected-state-sha256 requires append")
    record = json.loads(args.record.read_text(encoding="utf-8")) if args.record else None
    print(json.dumps(run(record=record, expected_state_sha256=args.expected_state_sha256)))


if __name__ == "__main__":
    main()
