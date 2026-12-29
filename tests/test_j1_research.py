"""Focused J1 queue, privacy, corpus and public-fetch safety checks."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
import os
import shutil
import signal
import socket
import sqlite3
from threading import Event, current_thread

import pytest

from autostop_manager import j1_browser, j1_fetch, j1_research as j1


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AUTOSTOP_J1_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOSTOP_J1_VIN_CACHE_DIR", str(tmp_path / "private-vin"))
    monkeypatch.setenv("AUTOSTOP_J1_VIN_RESEARCH_ENABLED", "0")
    monkeypatch.delenv("AUTOSTOP_J1_SEARXNG_URL", raising=False)
    monkeypatch.setattr(j1, "_STOP", False)
    j1_fetch._ROBOTS.clear()
    j1_fetch._HOST_NEXT.clear()
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def test_ordinary_worker_housekeeping_stays_in_disposable_cache(monkeypatch, tmp_path):
    from autostop_manager import j1_vin_store

    housekeeping = []

    def isolated_prune():
        root = Path(os.environ.get("AUTOSTOP_J1_VIN_CACHE_DIR", "/run/autostop-j1-vin"))
        assert root.is_relative_to(tmp_path)
        housekeeping.append(root)

    monkeypatch.setattr(j1_vin_store, "prune", isolated_prune)
    monkeypatch.setattr(j1, "search_public", lambda *_args, **_kwargs: ([], "synthetic"))
    created = j1.start_research("Synthetic public topic", ["synthetic public query"])
    assert created["ok"]
    j1.run_worker(once=True)
    assert housekeeping
    assert j1.research_status(created["job_id"])["status"] == "completed"


def test_idle_worker_reads_without_write_transaction_then_claims_new_job(monkeypatch):
    statements: list[str] = []
    connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    monkeypatch.setattr(j1, "search_public", lambda *_args, **_kwargs: ([], "synthetic"))
    idle_count = 0
    job_id = ""

    def next_tick(_delay):
        nonlocal idle_count, job_id
        idle_count += 1
        if idle_count == 1:
            statements.clear()  # Start measuring after startup and housekeeping.
        elif idle_count == 2:
            assert len([s for s in statements if s.lstrip().startswith("SELECT")]) == 1
            assert all(s.lstrip().startswith(("PRAGMA", "SELECT")) for s in statements)
            job_id = j1.start_research("Synthetic public topic", ["synthetic public query"])["job_id"]
        else:
            j1._on_stop(signal.SIGTERM, None)

    monkeypatch.setattr(j1.time, "sleep", next_tick)
    j1.run_worker()
    assert idle_count == 3
    assert j1.research_status(job_id)["status"] == "completed"


def test_idle_worker_shares_reader_without_pinning_snapshot(monkeypatch):
    clock = 100.0
    readers = []
    connect = sqlite3.connect
    claimed = []

    def traced_connect(database, *args, **kwargs):
        conn = connect(database, *args, **kwargs)
        if "mode=ro" in str(database):
            readers.append(conn)
        return conn

    def next_tick(delay):
        nonlocal clock
        assert delay == 2 and clock <= 110.0
        clock += delay
        if clock == 112.0:
            assert len(readers) == 1
            writer = connect(j1._db_path(), timeout=0)
            try:
                writer.execute(
                    """INSERT INTO jobs(id,objective,max_pages,status,created_at,updated_at)
                       VALUES ('next','synthetic',1,'queued','2000','2000')"""
                )
                writer.commit()
                assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
            finally:
                writer.close()

    def work(job_id):
        claimed.append((job_id, clock))
        j1._on_stop(signal.SIGTERM, None)

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    monkeypatch.setattr(j1.time, "monotonic", lambda: clock)
    monkeypatch.setattr(j1.time, "sleep", next_tick)
    monkeypatch.setattr(j1, "_work_job", work)
    j1.run_worker()
    assert claimed == [("next", 112.0)]
    for reader in readers:
        with pytest.raises(sqlite3.ProgrammingError):
            reader.execute("SELECT 1")


def test_idle_worker_reopens_a_replaced_queue(monkeypatch, tmp_path):
    replacement = tmp_path / "replacement.sqlite3"
    with j1._db() as conn:
        target = sqlite3.connect(replacement)
        try:
            conn.backup(target)
            target.execute(
                """INSERT INTO jobs(id,objective,max_pages,status,created_at,updated_at)
                   VALUES ('new','synthetic',1,'queued','2000','2000')"""
            )
            target.commit()
        finally:
            target.close()

    ticks = []
    claimed = []

    def next_tick(delay):
        assert not ticks
        ticks.append(delay)
        replacement.replace(j1._db_path())

    def work(job_id):
        claimed.append(job_id)
        j1._on_stop(signal.SIGTERM, None)

    monkeypatch.setattr(j1.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(j1.time, "sleep", next_tick)
    monkeypatch.setattr(j1, "_work_job", work)
    j1.run_worker()
    assert ticks == [2]
    assert claimed == ["new"]


def test_idle_worker_recognizes_missing_database_and_pending_url_backfill():
    assert j1._worker_needs_write(check_legacy_urls=False)
    with j1._db() as conn, conn:
        conn.execute(
            """INSERT INTO jobs(id,objective,max_pages,status,created_at,updated_at)
               VALUES ('legacy','legacy',1,'completed','2000','2000')"""
        )
        conn.executemany(
            "INSERT INTO documents(id,job_id,url,created_at) VALUES (?,'legacy',?,'2000')",
            [("invalid", "invalid"), ("valid", "https://example.org/")],
        )
    assert not j1._worker_needs_write(check_legacy_urls=False)
    assert j1._worker_needs_write(check_legacy_urls=True)
    with j1._db() as conn:
        assert dict(conn.execute("SELECT id,canonical_url FROM documents")) == {
            "invalid": "",
            "valid": "https://example.org/",
        }
    assert not j1._worker_needs_write(check_legacy_urls=True)


def test_idle_worker_checks_legacy_addresses_at_maintenance_interval(monkeypatch):
    from autostop_manager import j1_vin_store

    with j1._db() as conn, conn:
        conn.execute(
            """INSERT INTO jobs(id,objective,max_pages,status,created_at,updated_at)
               VALUES ('legacy','legacy',1,'completed','2000','2000')"""
        )
        conn.execute("INSERT INTO documents(id,job_id,url,created_at) VALUES ('old','legacy','invalid','2000')")

    clock = 100.0
    legacy_reads = []
    canonical_url = j1._canonical_url

    def parse_legacy_url(url, **kwargs):
        legacy_reads.append(clock)
        return canonical_url(url, **kwargs)

    def next_tick(delay):
        nonlocal clock
        clock += delay
        if clock > 160.0:
            j1._on_stop(signal.SIGTERM, None)

    monkeypatch.setattr(j1.time, "monotonic", lambda: clock)
    monkeypatch.setattr(j1.time, "sleep", next_tick)
    monkeypatch.setattr(j1_vin_store, "prune", lambda: None)
    monkeypatch.setattr(j1, "_canonical_url", parse_legacy_url)

    j1.run_worker()

    # Startup migration and two maintenance ticks. All other polls only read the queue.
    assert legacy_reads == [100.0, 100.0, 160.0]


@pytest.mark.parametrize("cancel", [False, True])
def test_search_stop_preserves_discoveries_and_requeues_only_running_jobs(monkeypatch, cancel):
    completed_query = "first public technical query"
    interrupted_query = "second public technical query"
    first_url = "https://example.org/first"
    partial_url = "https://example.org/partial"
    second_url = "https://example.org/second"
    job_id = j1.start_research("Synthetic public research", [completed_query, interrupted_query])["job_id"]
    calls = []

    def search(query, *, stop_requested, **_kwargs):
        calls.append(query)
        if query == completed_query:
            return [{"url": first_url}], "searxng"
        if calls.count(interrupted_query) == 1:
            if cancel:
                assert j1.research_cancel(job_id)["status"] == "cancelled"
            j1._on_stop(signal.SIGTERM, None)
            assert stop_requested()
            return [{"url": partial_url}], "search_interrupted"
        return [{"url": partial_url}, {"url": second_url}], "searxng"

    monkeypatch.setattr(j1, "search_public", search)
    monkeypatch.setattr(j1, "fetch_document", lambda *_args, **_kwargs: {"ok": False, "error": "requires_human"})
    j1.run_worker(once=True)
    assert j1.research_status(job_id)["status"] == ("cancelled" if cancel else "queued")
    with j1._db() as conn:
        assert list(map(tuple, conn.execute("SELECT query,status FROM queries ORDER BY id"))) == [
            (completed_query, "done"),
            (interrupted_query, "running" if cancel else "pending"),
        ]
        urls = {row[0] for row in conn.execute("SELECT url FROM documents")}
        assert urls == ({first_url} if cancel else {first_url, partial_url})
    if not cancel:
        monkeypatch.setattr(j1, "_STOP", False)
        j1.run_worker(once=True)
        assert j1.research_status(job_id)["status"] == "completed"
        assert calls == [completed_query, interrupted_query, interrupted_query]
        with j1._db() as conn:
            assert sorted(row[0] for row in conn.execute("SELECT url FROM documents")) == sorted(
                [first_url, partial_url, second_url]
            )


@pytest.mark.parametrize(
    ("queries", "failures", "retrieved", "unavailable"),
    [
        (["public failing query"], 1, 0, 0),
        (["public failing query", "public failing alternate", "public source query"], 2, 1, 0),
        (["public source query"], 0, 1, 0),
        (["public unreadable source query"], 0, 0, 1),
    ],
)
def test_completed_public_report_distinguishes_search_failures_from_unavailable_documents(
    monkeypatch, queries, failures, retrieved, unavailable
):
    url = "https://example.org/public-source"

    def search(query, **_kwargs):
        if "failing" in query:
            return [], "search_unavailable"
        target = url + "-unreadable" if "unreadable" in query else url
        return [{"url": target, "title": "Public source", "source": "synthetic"}], "synthetic"

    def fetch(target, **_kwargs):
        if target.endswith("-unreadable"):
            return {"ok": False, "error": "requires_human"}
        return {
            "ok": True,
            "url": target,
            "title": "Public source",
            "kind": "html",
            "text": "Public technical information.",
        }

    monkeypatch.setattr(j1, "search_public", search)
    monkeypatch.setattr(j1, "fetch_document", fetch)
    job_id = j1.start_research("Check public source coverage", queries)["job_id"]
    j1.run_worker(once=True)

    status = j1.research_status(job_id)
    result = j1.research_report(job_id)
    report = result["report"]
    expected_failures = [{"reason": "search_unavailable", "count": failures}] if failures else []
    assert status["status"] == result["status"] == "completed"
    assert status["search_failures"] == report["search_failures"] == expected_failures
    assert report["evidence_confidence"]["retrieved_sources"] == retrieved
    assert len(report["unavailable"]) == unavailable
    limitations = {item["code"] for item in report["limitations"]}
    assert ("search_access_limited" in limitations) is bool(failures)
    assert ("source_access_limited" in limitations) is bool(unavailable)


@pytest.mark.parametrize("phase", ["query", "document"])
def test_worker_failure_closes_claimed_phase_without_losing_completed_evidence(monkeypatch, phase):
    first_query = "existing public query"
    next_query = "follow up public query"
    source = "https://example.org/synthetic-source"
    search_calls = []
    fetch_calls = []

    def search(query, **_kwargs):
        search_calls.append(query)
        url = source if query == first_query else source + "-next"
        return [{"url": url}], "synthetic"

    def fetch(url, **_kwargs):
        fetch_calls.append(url)
        body = "Synthetic public text." if url == source else "Additional technical instructions for replacing a motor."
        return {"ok": True, "url": url, "title": "Public source", "kind": "text", "text": body}

    monkeypatch.setattr(j1, "search_public", search)
    monkeypatch.setattr(j1, "fetch_document", fetch)
    job_id = j1.start_research("Check durable public evidence", [first_query])["job_id"]
    j1.run_worker(once=True)
    assert j1.research_add_queries(job_id, [next_query])["ok"]
    if phase == "query":
        failure = "BEFORE INSERT ON documents"
    else:
        failure = "BEFORE UPDATE OF status ON documents WHEN NEW.status='fetched'"
    with j1._db() as conn:
        conn.execute(f"CREATE TRIGGER fail_result {failure} BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
        conn.commit()

    j1.run_worker(once=True)
    expected = [{"reason": "worker_failed", "count": 1}]
    status = j1.research_status(job_id)
    assert status["status"] == "failed"
    assert status["error"] == "worker_failed"
    assert status["pages_fetched"] == 1
    assert status["queries_done"] == (1 if phase == "query" else 2)
    assert status["queries_failed"] == int(phase == "query")
    assert status["pages_unavailable"] == int(phase == "document")
    assert status["search_failures"] == (expected if phase == "query" else [])
    assert status["page_failures"] == (expected if phase == "document" else [])

    j1.run_worker(once=True)
    assert j1.research_status(job_id) == status
    report = j1.research_report(job_id)["report"]
    assert {item["url"] for item in report["sources"]} == {source}
    assert report["search_failures"] == status["search_failures"]
    assert [item["reason"] for item in report["unavailable"]] == [item["reason"] for item in status["page_failures"]]
    assert not {"search_access_limited", "source_access_limited"} & {item["code"] for item in report["limitations"]}
    assert search_calls == [first_query, next_query]
    assert fetch_calls == ([source] if phase == "query" else [source, source + "-next"])


def test_pending_sources_are_read_before_searching_every_query(monkeypatch):
    first_url = "https://example.org/workshop"
    job_id = j1.start_research("Synthetic research", ["service bulletin", "related models"])["job_id"]
    events = []

    def search(query, **_kwargs):
        events.append(query)
        if query == "related models":
            partial = j1.research_results(job_id, "actuator")["results"]
            assert [item["url"] for item in partial] == [first_url]
            return [], "synthetic"
        return [{"url": first_url}], "synthetic"

    def fetch(url, **_kwargs):
        events.append(url)
        return {"ok": True, "url": url, "kind": "text", "text": "Inspect the actuator."}

    monkeypatch.setattr(j1, "search_public", search)
    monkeypatch.setattr(j1, "fetch_document", fetch)
    j1.run_worker(once=True)
    assert events == ["service bulletin", first_url, "related models"]
    assert j1.research_status(job_id)["status"] == "completed"


def test_public_fragment_citations_require_a_body_match_and_keep_snippets_bounded(monkeypatch):
    url = "https://example.org/P0910.pdf"
    body = "Guide to synthetic diagnostics.\f" + "x" * 1800 + " Sensor fault is caused by connector wear.\f"
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda *_args, **_kwargs: {
            "ok": True,
            "kind": "pdf",
            "url": url,
            "title": "P0910.pdf",
            "text": body,
            "extraction_method": "pdf_text",
            "fragments": j1_fetch._pdf_fragments(body),
        },
    )
    job = j1.research_sources(objective="Check service bulletin", source_urls=[url], idempotency_key="pdf-source-1")
    j1.run_worker(once=True)
    title_hit = j1.research_results(job["job_id"], "P0910")["results"][0]
    assert title_hit["excerpt"] == "P0910.pdf" and title_hit["url"] == url
    assert "page" not in title_hit and "source_url" not in title_hit
    body_hit = j1.research_results(job["job_id"], "sensor")["results"][0]
    assert body_hit["source_url"] == url + "#page=2"
    assert "[Sensor]" in body_hit["excerpt"] and len(body_hit["excerpt"]) <= j1_fetch.MAX_SEARCH_SNIPPET_CHARS


def test_similar_supplied_bulletins_keep_distinct_part_numbers_and_cited_excerpts(monkeypatch):
    urls = ["https://example.org/revision-a", "https://example.org/revision-b"]

    def fetch(url, **_kwargs):
        part = "AX242" if url == urls[0] else "AX243"
        content = (
            "<h1>Service manual</h1>"
            + "Standard revision instructions. " * 120
            + f'<h2 id="failure">Failure analysis</h2><p>Noise is caused by wear in component {part}.</p>'
        ).encode()
        return j1_fetch._extract_static_content("text/html", content, url, {}) | {"url": url}

    monkeypatch.setattr(j1, "fetch_document", fetch)
    job = j1.research_sources(objective="Compare part revisions", source_urls=urls, idempotency_key="parts-revisions")
    j1.run_worker(once=True)
    for url, part in zip(urls, ["AX242", "AX243"], strict=True):
        hit = j1.research_results(job["job_id"], part)["results"][0]
        assert hit["source_url"] == url + "#failure"
    report = j1.research_report(job["job_id"])["report"]
    assert {cause["source_url"] for cause in report["alternative_causes"]} == {url + "#failure" for url in urls}


def test_general_report_keeps_distinct_cited_causes_from_the_same_source(monkeypatch):
    guide = "https://www.hella.com/bench-guide"
    notes = "https://engineering.example.org/bench-notes"
    inlet = "Bench pump loss of prime was caused by an air leak at the inlet joint."
    seal = "Intermittent loss of prime was caused by a torn inlet seal."
    valve = "Loss of prime after storage was caused by a stuck foot valve."
    excerpts = {guide: (inlet, seal), notes: (inlet, valve)}

    def fetch(url, **_kwargs):
        content = '<h2 id="observations">Bench observations</h2>' + "".join(f"<p>{text}</p>" for text in excerpts[url])
        return j1_fetch._extract_static_content("text/html", content.encode(), url, {}) | {"url": url}

    monkeypatch.setattr(j1, "fetch_document", fetch)
    job = j1.research_sources(
        objective="Find observed causes for a bench pump losing prime",
        source_urls=[guide, notes],
        idempotency_key="multiple-cited-pump-causes",
    )
    j1.run_worker(once=True)
    report = j1.research_report(job["job_id"])["report"]
    assert [(cause["excerpt"], cause["source_url"]) for cause in report["alternative_causes"]] == [
        (inlet, guide + "#observations"),
        (valve, notes + "#observations"),
        (seal, guide + "#observations"),
    ]
    assert all(cause["status"] == "unverified_source_mention" for cause in report["alternative_causes"])
    assert not {"no_exact_context_match", "frequency_not_measured"} & {item["code"] for item in report["limitations"]}


def test_report_counts_the_whole_corpus_beyond_its_twenty_source_examples(monkeypatch):
    urls = [f"https://example.com/parts/{n}" for n in range(20)]
    last = "https://example.org/parts/more"
    job = j1.research_sources(objective="Read public catalogues", source_urls=urls, idempotency_key="parts-corpus")
    assert j1.research_sources(job_id=job["job_id"], source_urls=[last])["added"] == 1
    monkeypatch.setattr(
        j1, "fetch_document", lambda url, **_: {"ok": True, "url": url, "kind": "text", "text": "Description " + url}
    )
    j1.run_worker(once=True)
    report = j1.research_report(job["job_id"])["report"]
    assert len(report["sources"]) == 20
    confidence = report["evidence_confidence"]
    assert confidence["retrieved_sources"] == sum(confidence["source_tiers"].values()) == 21
    assert confidence["independent_domains"] == 2
    assert "source_list_truncated" in {item["code"] for item in report["limitations"]}


def test_private_input_rejected_before_cache_write(tmp_path: Path) -> None:
    compact = "WBA" + "0" * 14  # synthetic VIN-shaped input
    separated = "WBA " + "0" * 6 + " " + "0" * 8
    for private in (
        compact,
        separated,
        "WBA 000 000 000 000 00",
        "WBA000 0000 0000 000",
        "owner@example.org",
        "+7 999 123 45 67",
        "Bearer abcdefghijklmnop",
    ):
        assert not j1.start_research(f"Investigate {private}", ["public topic"])["ok"]
        assert not j1.start_research("public topic", [f"Investigate {private}"])["ok"]
        assert not j1_fetch.public_url("https://example.org/?q=" + private)
    assert not (tmp_path / "research.sqlite3").exists()


def test_ordinary_english_search_phrase_is_not_mistaken_for_vin() -> None:
    objective = "Public SQLite full-text search documentation"
    assert not j1_fetch.contains_sensitive(objective)
    assert j1_fetch.redact_sensitive(objective) == objective
    assert j1.start_research(objective, ["SQLite FTS5 official documentation"], max_pages=1)["ok"]


def test_automotive_profile_builds_balanced_bounded_plan() -> None:
    created = j1.start_research(
        "Investigate intermittent fuel-injection misfire evidence",
        automotive_context={
            "make": "Lexus",
            "model": "RX200T",
            "year": 2017,
            "engine": "8AR-FTS",
            "system": "fuel injection",
            "symptom": "intermittent misfire",
            "dtc": "P0300, P0304",
            "part_number": "23209-36030",
        },
    )

    assert created["ok"] is True
    assert created["profile"] == j1.AUTOMOTIVE_PROFILE
    assert created["max_pages"] == j1.AUTOMOTIVE_MAX_PAGES
    assert created["query_count"] == 4
    status = j1.research_status(created["job_id"])
    assert status["profile"] == j1.AUTOMOTIVE_PROFILE
    intents = {item["intent"] for item in status["query_plan"]}
    assert intents == {"official_bulletin_en", "technical_diagnosis_en", "technical_diagnosis_ru", "catalog_fitment_en"}
    assert status["query_suggestions"] == []
    followup = [f"public follow-up question {number}" for number in range(8)]
    assert j1.research_add_queries(created["job_id"], followup)["queries_total"] == j1.AUTOMOTIVE_MAX_QUERIES
    assert (
        j1.research_add_queries(created["job_id"], ["one more public query"])["error"]["code"] == "query_limit_reached"
    )


def test_automotive_profile_rejects_sensitive_context_before_cache_write(tmp_path: Path) -> None:
    private = "WBA" + "0" * 14
    result = j1.start_research(
        "Investigate public fuel system evidence",
        automotive_context={"make": "Lexus", "part_number": "23209-36030", "symptom": private},
    )

    assert result["ok"] is False
    assert not (tmp_path / "research.sqlite3").exists()


def test_automotive_report_separates_evidence_from_hypotheses_and_frequency(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = [
        "https://static.nhtsa.gov/odi/tsbs/2021/MC-10000000-0001.pdf",
        "https://www.denso.com/technical/lexus-rx200t-injection-note",
        "https://club-lexus.ru/forum/index.php?/topic/8ar-fts-injectors/",
    ]
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda _query, **_kwargs: ([{"url": url, "title": url, "source": "searxng"} for url in urls], "searxng"),
    )

    def fetch(url: str, **_kwargs: object) -> dict[str, object]:
        if "nhtsa" in url:
            text = (
                "Lexus RX200T 2017 8AR-FTS fuel injection technical bulletin. The symptom may be caused by "
                "injector seal leakage. The monitored sample found 12 of 100 vehicles with fuel injection leakage."
            )
        elif "denso" in url:
            text = (
                "Lexus RX200T 2017 8AR-FTS fuel injection diagnostic reference. The condition may be caused by "
                "fuel pressure loss during a documented test."
            )
        else:
            text = "Lexus RX200T 2017 8AR-FTS owner forum: one repair experience after injector replacement."
        return {"ok": True, "url": url, "title": "Research source", "kind": "html", "text": text}

    monkeypatch.setattr(j1, "fetch_document", fetch)
    created = j1.start_research(
        "Investigate fuel injection evidence",
        automotive_context={
            "make": "Lexus",
            "model": "RX200T",
            "year": "2017",
            "engine": "8AR-FTS",
            "system": "fuel injection",
            "symptom": "misfire",
        },
    )
    assert created["ok"]
    j1.run_worker(once=True)

    report = j1.research_report(created["job_id"])
    assert report["ok"] is True
    assert report["schema"] == j1.REPORT_SCHEMA
    payload = report["report"]
    assert payload["evidence_confidence"]["level"] == "high"
    assert payload["evidence_confidence"]["source_tiers"] == {"A": 1, "B": 1, "C": 0, "D": 1, "unrated": 0}
    assert payload["frequency"]["status"] == "measured_in_source"
    assert payload["confirmed"][0]["source_tier"] == "A"
    assert payload["confirmed"][0]["applicability"] == "exact"
    assert payload["alternative_causes"][0]["status"] == "unverified_source_mention"
    assert payload["crm_written"] is False
    assert payload["fitment_confirmed"] is False


def test_discovery_evidence_survives_fetch_and_inaccessible_official_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    official = "https://static.nhtsa.gov/odi/tsbs/2021/MC-10000000-0001.pdf"
    blocked = "https://techinfo.toyota.com/8ar/repair-procedure"
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda _query, **_kwargs: (
            [
                {
                    "url": official,
                    "title": "8AR fuel system bulletin",
                    "snippet": "Public bulletin excerpt for 8AR fuel system.",
                    "source": "searxng",
                    "engines": ["brave", "google"],
                    "search_rank": 1,
                },
                {
                    "url": blocked,
                    "title": "Toyota repair procedure",
                    "snippet": "Requires an authorized portal session.",
                    "source": "searxng",
                    "engines": ["qwant"],
                    "search_rank": 2,
                },
            ],
            "searxng",
        ),
    )
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda url, **_kwargs: (
            {
                "ok": True,
                "url": url,
                "title": "NHTSA bulletin",
                "kind": "pdf",
                "text": "Lexus RX200T 2017 8AR-FTS fuel injection bulletin.",
            }
            if url == official
            else {"ok": False, "error": "requires_human"}
        ),
    )
    created = j1.start_research("Review public fuel system evidence", ["8AR fuel system bulletin"], max_pages=3)
    assert created["ok"]
    j1.run_worker(once=True)

    results = j1.research_results(created["job_id"])["results"]
    first = next(item for item in results if item["url"] == official)
    assert (first["source_tier"], first["search_rank"], first["search_engines"]) == (
        "A",
        1,
        ["brave", "google"],
    )
    assert first["search_snippet"] == "Public bulletin excerpt for 8AR fuel system."
    status = j1.research_status(created["job_id"])
    assert status["coverage"]["discovered_source_tiers"] == [{"source_tier": "A", "count": 2}]
    report = j1.research_report(created["job_id"])["report"]
    assert report["sources"][0]["search_rank"] == 1
    assert len(report["unavailable"]) == 1
    unavailable = report["unavailable"][0]
    assert unavailable["url"] == blocked
    assert unavailable["title"] == "Toyota repair procedure"
    assert unavailable["reason"] == "requires_human"
    assert unavailable["source_class"] == "official_registry"
    assert unavailable["source_tier"] == "A"


def test_report_rejects_unrelated_population_count(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://static.nhtsa.gov/odi/tsbs/2021/MC-10000000-0001.pdf"
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda _query, **_kwargs: ([{"url": url, "title": "Bulletin", "source": "searxng"}], "searxng"),
    )
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda _url, **_kwargs: {
            "ok": True,
            "url": url,
            "title": "Bulletin",
            "kind": "pdf",
            "text": "Lexus RX200T 2017 8AR-FTS fuel injection bulletin: 12 of 100 vehicles have fuel injection.",
        },
    )
    created = j1.start_research(
        "Review fuel injection failure evidence",
        automotive_context={
            "make": "Lexus",
            "model": "RX200T",
            "year": "2017",
            "engine": "8AR-FTS",
            "system": "fuel injection",
            "symptom": "misfire",
        },
    )
    assert created["ok"]
    j1.run_worker(once=True)
    assert j1.research_report(created["job_id"])["report"]["frequency"] == {
        "status": "not_measured",
        "reason": "no_qualified_population_measurement",
    }


def test_report_keeps_manual_mirror_in_tier_d(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://www.oemdtc.com/12345/lexus-rx200t-injection-note"
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda _query, **_kwargs: ([{"url": url, "title": "Mirror", "source": "searxng"}], "searxng"),
    )
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda _url, **_kwargs: {
            "ok": True,
            "url": url,
            "title": "Manual mirror",
            "kind": "html",
            "text": "Lexus RX200T 2017 8AR-FTS fuel injection reference.",
        },
    )
    created = j1.start_research("Review mirror provenance", ["8AR reference"], max_pages=1)
    assert created["ok"]
    j1.run_worker(once=True)
    report = j1.research_report(created["job_id"])["report"]
    assert report["sources"][0]["source_tier"] == "D"
    assert report["sources"][0]["confidence"] == "low"


def test_report_does_not_treat_owner_numbers_as_frequency(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://club-lexus.ru/forum/index.php?/topic/injection/"
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda _query, **_kwargs: ([{"url": url, "title": "Owner forum", "source": "searxng"}], "searxng"),
    )
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda _url, **_kwargs: {
            "ok": True,
            "url": url,
            "title": "Owner forum",
            "kind": "html",
            "text": "Lexus RX200T 8AR-FTS fuel injection forum report: 12 of 100 vehicles mentioned by users.",
        },
    )
    created = j1.start_research(
        "Investigate owner reports",
        automotive_context={
            "make": "Lexus",
            "model": "RX200T",
            "engine": "8AR-FTS",
            "system": "fuel injection",
        },
    )
    j1.run_worker(once=True)

    report = j1.research_report(created["job_id"])
    assert report["report"]["frequency"] == {
        "status": "not_measured",
        "reason": "no_qualified_population_measurement",
    }


def test_queue_worker_search_document_incremental_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda query, **_kwargs: (
            [{"url": "https://example.org/article", "title": "Useful case", "source": "searxng"}],
            "searxng",
        ),
    )
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda url, **_kwargs: {
            "ok": True,
            "url": url,
            "title": "Useful case",
            "kind": "html",
            "text": "Repair case: " + "diagnosis and outcome " * 80,
        },
    )
    created = j1.start_research("Investigate a public issue", ["first query"], max_pages=3)
    assert created["ok"]
    assert j1.probe()["ok"]
    assert j1.start_research("another", ["query"])["error"]["code"] == "j1_busy"
    j1.run_worker(once=True)
    job_id = created["job_id"]
    status = j1.research_status(job_id)
    assert status["status"] == "completed"
    assert (status["pages_fetched"], status["queries_done"]) == (1, 1)
    listing = j1.research_results(job_id)
    assert listing["total"] == 1
    assert listing["results"][0]["status"] == "fetched"
    assert listing["results"][0]["retrieved_at"]
    document_id = listing["results"][0]["document_id"]
    first = j1.research_document(job_id, document_id, max_chars=100)
    assert first["next_offset"] == 100
    assert j1.research_document(job_id, document_id, offset=100, max_chars=100)["text"]
    hits = j1.research_results(job_id, query="diagnosis")
    assert hits["total"] == 1
    assert hits["results"][0]["document_id"] == document_id
    assert j1.research_add_queries(job_id, ["second query"])["added"] == 1
    j1.run_worker(once=True)
    assert j1.research_status(job_id)["queries_done"] == 2
    assert j1.research_results(job_id)["total"] == 1  # URL deduplication


def test_failed_pages_visible_and_restart_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda query, **_kwargs: (
            [{"url": "https://example.org/blocked", "title": "Blocked", "source": "searxng"}],
            "searxng",
        ),
    )
    monkeypatch.setattr(j1, "fetch_document", lambda _url, **_kwargs: {"ok": False, "error": "robots_disallowed"})
    created = j1.start_research("Investigate", ["public query"])
    job_id = created["job_id"]
    with j1._db() as conn:
        conn.execute("UPDATE jobs SET status='running' WHERE id=?", (job_id,))
        conn.execute("UPDATE queries SET status='running' WHERE job_id=?", (job_id,))
        conn.commit()
    j1.run_worker(once=True)
    status = j1.research_status(job_id)
    assert status["status"] == "completed"
    assert status["page_failures"] == [{"reason": "robots_disallowed", "count": 1}]
    listing = j1.research_results(job_id)
    assert listing["results"][0]["url"] == "https://example.org/blocked"
    assert listing["results"][0]["error"] == "robots_disallowed"
    assert not j1.research_document(job_id, listing["results"][0]["document_id"])["ok"]
    assert j1.research_cancel(job_id)["status"] == "completed"


def test_cancel_and_validation() -> None:
    created = j1.start_research("Investigate", ["public query"])
    job_id = created["job_id"]
    assert j1.research_cancel(job_id)["status"] == "cancelled"
    assert j1.research_add_queries(job_id, ["new query"])["error"]["code"] == "job_not_extendable"
    assert j1.research_results("bad")["error"]["code"] == "job_id_invalid"
    assert j1.research_results(job_id, cursor=-1)["error"]["code"] == "pagination_invalid"
    assert j1.research_document(job_id, "bad")["error"]["code"] == "identifier_invalid"
    assert j1.start_research("Investigate", ["public query"], max_pages=301)["error"]["code"] == "max_pages_invalid"
    assert not j1.start_research("Inspect http://127.0.0.1/private", ["public query"])["ok"]
    assert not j1.start_research("Investigate", ["read file:///etc/passwd"])["ok"]
    assert not j1.start_research("Investigate", ["http://localhost/private"])["ok"]


def test_public_dns_and_redirect_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    def mixed_dns(*_args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]

    monkeypatch.setattr(j1_fetch.socket, "getaddrinfo", mixed_dns)
    with pytest.raises(ValueError, match="unsafe_dns_answer"):
        j1_fetch._public_address("example.org", 443)

    class RedirectResponse:
        status = 302
        closed = False

        def getheaders(self) -> list[tuple[str, str]]:
            return [("Location", "https://second.example/private")]

        def close(self) -> None:
            self.closed = True

    class FakeConnection:
        calls = 0

        def __init__(self, *_args: object) -> None:
            FakeConnection.calls += 1

        def request(self, *_args: object, **_kwargs: object) -> None:
            pass

        def getresponse(self) -> RedirectResponse:
            return RedirectResponse()

        def close(self) -> None:
            pass

    monkeypatch.setattr(j1_fetch, "_public_address", lambda *_args: "1.1.1.1")
    monkeypatch.setattr(j1_fetch, "_PinnedHTTPS", FakeConnection)
    monkeypatch.setattr(j1_fetch, "_robots_policy", lambda _url: (False, 1.0))
    with pytest.raises(ValueError, match="redirect_robots_disallowed"):
        j1_fetch._request_public("https://first.example/page", max_bytes=100, check_redirect_robots=True)
    assert FakeConnection.calls == 1


def test_public_extract_redacts_and_pdf_failure_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    body = b"<html><title>Case</title><nav>Navigation</nav><p>Useful repair details</p></html>"
    title, text = j1_fetch._html_to_text(body, {"content-type": "text/html; charset=utf-8"})
    assert title == "Case" and "Useful repair" in text and "Navigation" not in text
    assert "[redacted]" in j1_fetch.redact_sensitive("contact owner@example.org")
    assert j1_fetch._pdf_to_text(b"not a PDF") == ""
    monkeypatch.setattr(j1_fetch, "_robots_policy", lambda _url: (True, 1.0))
    monkeypatch.setattr(j1_fetch, "_rate_limit", lambda *_args: None)
    monkeypatch.setattr(
        j1_fetch,
        "_request_public",
        lambda *_args, **_kwargs: (429, {"content-type": "text/html"}, b"", "https://example.org/page"),
    )
    assert j1_fetch.fetch_document("https://example.org/page")["error"] == "rate_limited"


def test_pdf_text_extracts_locally_without_retaining_pdf() -> None:
    if not shutil.which("pdftotext"):
        pytest.skip("pdftotext unavailable")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length 45 >>\nstream\nBT /F1 12 Tf 100 700 Td (J1 PUBLIC DATA) Tj ET\nendstream",
    ]
    pdf = b"%PDF-1.4\n"
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(pdf)
    pdf += f"xref\n0 {len(offsets)}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        pdf += f"{offset:010d} 00000 n \n".encode()
    pdf += f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    assert "J1 PUBLIC DATA" in j1_fetch._pdf_to_text(pdf)


def test_capacity_failure_is_visible_to_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(j1, "MAX_CORPUS_BYTES", 1000)
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda _query, **_kwargs: (
            [{"url": "https://example.org/page", "title": "Title", "source": "searxng"}],
            "searxng",
        ),
    )
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda url, **_kwargs: {
            "ok": True,
            "url": url,
            "title": "Title",
            "kind": "html",
            "text": "public detail " * 100,
        },
    )
    job_id = j1.start_research("Investigate", ["public query"])["job_id"]
    j1.run_worker(once=True)
    status = j1.research_status(job_id)
    assert status["page_failures"] == [{"reason": "cache_capacity_reached", "count": 1}]
    assert j1.research_results(job_id)["results"][0]["error"] == "cache_capacity_reached"


def test_generic_retention_still_expires_old_completed_jobs_and_keeps_queued_jobs() -> None:
    jobs = []
    for days, status in ((8, "completed"), (6, "completed"), (8, "queued")):
        created = j1.start_research("Public queue retention", ["temporary public sources"])
        assert created["ok"], created
        jobs.append(created["job_id"])
        with j1._db() as connection:
            connection.execute(
                "UPDATE jobs SET status=?,created_at=? WHERE id=?",
                (status, (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds"), jobs[-1]),
            )
            connection.commit()

    with j1._db() as connection:
        j1._prune(connection)
        assert connection.execute("SELECT COUNT(*) FROM queries WHERE job_id=?", (jobs[0],)).fetchone()[0] == 0
    assert j1.research_status(jobs[0])["error"]["code"] == "job_not_found"
    assert j1.research_status(jobs[1])["status"] == "completed"
    assert j1.research_status(jobs[2])["status"] == "queued"


def test_stage1_metadata_coverage_and_safe_suggestions(monkeypatch: pytest.MonkeyPatch) -> None:
    discovered = "https://static.nhtsa.gov/odi/tsbs/2014/SB-10063500-2280.pdf?utm_source=test&edition=2014&_ga=ignore"
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda _query, **_kwargs: ([{"url": discovered, "title": "Steering bulletin", "source": "searxng"}], "searxng"),
    )
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda _url, **_kwargs: {
            "ok": True,
            "url": discovered,
            "title": "Steering Bulletin",
            "kind": "pdf",
            "text": "Technical steering repair bulletin " * 25,
        },
    )
    created = j1.start_research("Mercedes steering rack evidence", ["W212 steering rack failure"], max_pages=2)
    assert created["ok"]
    j1.run_worker(once=True)
    job_id = created["job_id"]
    item = j1.research_results(job_id)["results"][0]
    assert item["canonical_url"] == "https://static.nhtsa.gov/odi/tsbs/2014/SB-10063500-2280.pdf?edition=2014"
    assert item["source_class"] == "official_registry"
    assert item["source_basis"].startswith("registry:official:nhtsa.gov:")
    assert item["language"] == "en"
    assert item["extraction_method"] == "pdf_text"
    status = j1.research_status(job_id)
    assert status["coverage"]["languages"] == [{"language": "en", "count": 1}]
    assert status["coverage"]["source_classes"] == [{"source_class": "official_registry", "count": 1}]
    assert status["coverage"]["extraction_methods"] == [{"extraction_method": "pdf_text", "count": 1}]
    assert status["coverage"]["search_providers"] == [{"provider": "searxng", "queries": 1, "done": 1, "failed": 0}]
    assert {suggestion["language"] for suggestion in status["query_suggestions"]} == {"ru", "en"}
    assert all(suggestion["query"] not in ["W212 steering rack failure"] for suggestion in status["query_suggestions"])


def test_stage1_duplicate_link_preserves_original_source(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = ["https://example.org/first", "https://example.net/mirror"]
    original = "technical steering report " * 120
    near_copy = original.replace("report", "bulletin", 1)
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda _query, **_kwargs: ([{"url": url, "title": url, "source": "searxng"} for url in urls], "searxng"),
    )
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda url, **_kwargs: {
            "ok": True,
            "url": url,
            "title": url,
            "kind": "html",
            "text": original if url == urls[0] else near_copy,
        },
    )
    job_id = j1.start_research("Public steering evidence", ["steering rack bulletin"], max_pages=3)["job_id"]
    j1.run_worker(once=True)
    results = j1.research_results(job_id)["results"]
    primary = next(item for item in results if item["status"] == "fetched")
    duplicate = next(item for item in results if item["status"] == "duplicate")
    assert duplicate["duplicate_of"] == primary["document_id"]
    assert duplicate["duplicate"]["url"] == primary["url"]
    assert duplicate["duplicate"]["kind"] == "near"
    assert duplicate["duplicate"]["similarity"] and duplicate["duplicate"]["similarity"] > 0.9
    duplicate_read = j1.research_document(job_id, duplicate["document_id"])
    assert not duplicate_read["ok"]
    assert duplicate_read["duplicate"]["url"] == primary["url"]
    status = j1.research_status(job_id)
    assert (status["pages_fetched"], status["pages_duplicates"], status["pages_unavailable"]) == (1, 1, 0)


def test_stage1_migrates_legacy_cache_additively(tmp_path: Path) -> None:
    database = tmp_path / "research.sqlite3"
    conn = sqlite3.connect(database)
    conn.executescript(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY, objective TEXT NOT NULL, max_pages INTEGER NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE queries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
            query TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            provider TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE documents (
            id TEXT PRIMARY KEY, job_id TEXT NOT NULL, url TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
            body TEXT NOT NULL DEFAULT '', content_hash TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
            retrieved_at TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute(
        "INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
        ("a" * 32, "Public evidence", 1, "completed", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", ""),
    )
    conn.execute(
        "INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "b" * 32,
            "a" * 32,
            "https://example.org/report?utm_source=x&edition=2",
            "",
            "",
            "html",
            "fetched",
            "public body",
            "x",
            "",
            "2026-01-01T00:00:00+00:00",
            "",
        ),
    )
    conn.commit()
    conn.close()
    with j1._db() as migrated:
        columns = {row[1] for row in migrated.execute("PRAGMA table_info(documents)")}
        canonical = migrated.execute("SELECT canonical_url,source_class FROM documents").fetchone()
    assert {
        "canonical_url",
        "language",
        "extraction_method",
        "source_class",
        "source_basis",
        "duplicate_of",
        "content_simhash",
    }.issubset(columns)
    assert canonical["canonical_url"] == "https://example.org/report?edition=2"
    assert canonical["source_class"] == "unknown"


@pytest.mark.parametrize(
    ("status", "body", "expected_allowed", "expected_delay"),
    [
        (200, b"User-agent: *\nDisallow: /private\nCrawl-delay: 4", False, 4.0),
        (200, b"\xef\xbb\xbfUser-agent: *\nDisallow: /\n", False, 1.0),
        (200, b"\xef\xbb\xbfUser-agent: *\nDisallow: /other\n", True, 1.0),
        (404, b"", True, 1.0),
        (503, b"", False, 1.0),
    ],
)
def test_robots_policy_obeys_rules_and_caches(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: bytes,
    expected_allowed: bool,
    expected_delay: float,
) -> None:
    requests: list[str] = []

    def robots_response(url: str, **_kwargs: object) -> tuple[int, dict[str, str], bytes, str]:
        requests.append(url)
        return status, {}, body, url

    monkeypatch.setattr(j1_fetch, "_request_public", robots_response)
    target = "https://example.org/private/report"
    assert j1_fetch._robots_policy(target) == (expected_allowed, expected_delay)
    assert j1_fetch._robots_policy(target) == (expected_allowed, expected_delay)
    assert requests == ["https://example.org/robots.txt"]


@pytest.mark.parametrize(
    ("status", "headers", "body", "expected"),
    [
        (401, {"content-type": "text/html"}, b"", "access_restricted"),
        (503, {"content-type": "text/html"}, b"", "http_server_error"),
        (200, {"content-type": "image/png"}, b"image", "unsupported_media"),
        (200, {"content-type": "text/html"}, b"<p>short</p>", "browser_isolation_unverified"),
        (200, {"content-type": "text/plain"}, b"captcha " * 20, "requires_human"),
        (200, {"content-type": "application/pdf"}, b"bad pdf", "ocr_invalid_pdf"),
    ],
)
def test_fetch_document_reports_specific_unavailable_reason(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    body: bytes,
    expected: str,
) -> None:
    monkeypatch.setattr(j1_fetch, "_robots_policy", lambda _url: (True, 1.0))
    monkeypatch.setattr(j1_fetch, "_rate_limit", lambda *_args: None)
    monkeypatch.setattr(
        j1_fetch,
        "_request_public",
        lambda *_args, **_kwargs: (status, headers, body, "https://example.org/report"),
    )
    if expected == "ocr_invalid_pdf":
        monkeypatch.setattr(j1_fetch, "_pdf_to_text", lambda _body: "")
    if expected == "browser_isolation_unverified":
        monkeypatch.setattr(j1_browser, "isolation_verified", lambda: False)
    assert j1_fetch.fetch_document("https://example.org/report")["error"] == expected


def test_fetch_document_html_plain_text_and_pdf_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(j1_fetch, "_robots_policy", lambda _url: (True, 1.0))
    monkeypatch.setattr(j1_fetch, "_rate_limit", lambda *_args: None)
    responses = [
        (
            200,
            {"content-type": "text/html"},
            b"<title>Case</title><p>Public details " + b"x" * 100 + b"</p>",
            "https://example.org/report",
        ),
        (200, {"content-type": "text/plain"}, b"Public plain report " + b"x" * 100, "https://example.org/report.txt"),
        (200, {"content-type": "application/pdf"}, b"%PDF-1.4", "https://example.org/report.pdf"),
    ]
    monkeypatch.setattr(j1_fetch, "_request_public", lambda *_args, **_kwargs: responses.pop(0))
    monkeypatch.setattr(j1_fetch, "_pdf_to_text", lambda _body: "Public PDF report " + "x" * 100)
    html = j1_fetch.fetch_document("https://example.org/report")
    plain = j1_fetch.fetch_document("https://example.org/report.txt")
    pdf = j1_fetch.fetch_document("https://example.org/report.pdf")
    assert (html["kind"], html["title"]) == ("html", "Case")
    assert (plain["kind"], plain["title"]) == ("text", "")
    assert (pdf["kind"], pdf["title"]) == ("pdf", "report.pdf")
    assert all(result["ok"] and len(result["text"]) >= 80 for result in (html, plain, pdf))


def test_public_request_rejects_oversize_and_compressed_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        status = 200

        def __init__(self, headers: dict[str, str], body: bytes) -> None:
            self.headers = headers
            self.body = body
            self.closed = False

        def getheaders(self) -> list[tuple[str, str]]:
            return list(self.headers.items())

        def read(self, count: int) -> bytes:
            return self.body[:count]

        def close(self) -> None:
            self.closed = True

    class FakeConnection:
        def __init__(self, *_args: object) -> None:
            pass

        def request(self, *_args: object, **_kwargs: object) -> None:
            pass

        def getresponse(self) -> Response:
            return responses.pop(0)

        def close(self) -> None:
            pass

    monkeypatch.setattr(j1_fetch, "_public_address", lambda *_args: "1.1.1.1")
    monkeypatch.setattr(j1_fetch, "_PinnedHTTPS", FakeConnection)
    responses = [
        Response({"content-length": "101"}, b""),
        Response({}, b"x" * 101),
        Response({"content-encoding": "gzip"}, b"ok"),
        Response({"content-type": "text/plain"}, b"public"),
    ]
    for reason in ("document_too_large", "document_too_large", "unsupported_content_encoding"):
        with pytest.raises(ValueError, match=reason):
            j1_fetch._request_public("https://example.org/data", max_bytes=100)
    assert j1_fetch._request_public("https://example.org/data", max_bytes=100) == (
        200,
        {"content-type": "text/plain"},
        b"public",
        "https://example.org/data",
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://synthetic-user:synthetic-secret@127.0.0.1:8890",
        "http://127.0.0.1:8890?synthetic=1",
        "http://127.0.0.1:8890#synthetic",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:synthetic",
        "http://[::1:8890",
        "https://127.0.0.1:8890",
        "http://example.invalid:8890",
    ],
)
def test_searxng_probe_and_executor_reject_same_invalid_endpoints(monkeypatch, endpoint):
    with j1._db():
        pass
    monkeypatch.setenv("AUTOSTOP_J1_SEARXNG_URL", endpoint)
    monkeypatch.setattr(j1_browser, "browser_status", lambda: {"browser_ready": False})
    monkeypatch.setattr(j1_fetch.http.client, "HTTPConnection", lambda *_a, **_kw: pytest.fail("invalid endpoint used"))
    fallback_urls = []

    def reject_fallback_robots(url):
        fallback_urls.append(url)
        return False, 0.0

    monkeypatch.setattr(j1_fetch, "_robots_policy", reject_fallback_robots)
    assert j1.probe() == {"ok": False, "schema": j1.SCHEMA, "error": {"code": "searxng_url_invalid"}}
    with pytest.raises(ValueError, match=r"^searxng_url_invalid$"):
        j1_fetch._search_searxng("synthetic technical topic", endpoint)
    assert not fallback_urls

    assert j1_fetch.search_public("synthetic technical topic", searxng_url=endpoint) == ([], "search_unavailable")
    assert fallback_urls == ["https://html.duckduckgo.com/html/?q=synthetic+technical+topic"]


@pytest.mark.parametrize(
    "endpoint",
    ["", "http://127.0.0.1", "http://127.0.0.1:8890", "http://[::1]:8890/subpath/"],
)
def test_probe_accepts_optional_and_valid_loopback_search_configuration(monkeypatch, endpoint):
    with j1._db():
        pass
    monkeypatch.setenv("AUTOSTOP_J1_SEARXNG_URL", endpoint)
    monkeypatch.setattr(j1_browser, "browser_status", lambda: {"browser_ready": False})
    monkeypatch.setattr(j1_fetch.http.client, "HTTPConnection", lambda *_a, **_kw: pytest.fail("probe opened HTTP"))
    monkeypatch.setattr(j1_fetch, "_robots_policy", lambda *_a: pytest.fail("probe started fallback"))
    status = j1.probe()
    assert status["ok"] and status["cache_ready"]
    assert status["search_configured"] is bool(endpoint)


def test_search_searxng_filters_private_results_then_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        status = 200

        def read(self, _count: int) -> bytes:
            return b'{"results":[{"url":"https://example.org/article","title":"Public report"},{"url":"http://127.0.0.1/private","title":"Private"}]}'

        def close(self) -> None:
            pass

    class FakeConnection:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def request(self, *_args: object, **_kwargs: object) -> None:
            pass

        def getresponse(self) -> Response:
            return Response()

        def close(self) -> None:
            pass

    monkeypatch.setattr(j1_fetch.http.client, "HTTPConnection", FakeConnection)
    rows = j1_fetch.search_public("public topic", searxng_url="http://127.0.0.1:8080")[0]
    assert [row["url"] for row in rows] == ["https://example.org/article"]
    assert rows[0]["title"] == "Public report"
    assert rows[0]["snippet"] == ""
    assert rows[0]["source"] == "searxng"
    assert rows[0]["engines"] == ["bing", "searxng_default", "yahoo"]
    assert (rows[0]["source_class"], rows[0]["source_tier"], rows[0]["search_rank"]) == (
        "unknown",
        "unclassified",
        1,
    )
    with pytest.raises(ValueError, match="searxng_url_invalid"):
        j1_fetch._search_searxng("public topic", "http://example.org/search")

    monkeypatch.setattr(j1_fetch, "_search_searxng", lambda *_args: [])
    monkeypatch.setattr(j1_fetch, "_robots_policy", lambda _url: (True, 1.0))
    monkeypatch.setattr(j1_fetch, "_rate_limit", lambda *_args: None)
    monkeypatch.setattr(
        j1_fetch,
        "_request_public",
        lambda *_args, **_kwargs: (
            200,
            {"content-type": "text/html"},
            b'<a class="result__a" href="https://example.org/second">Another public report</a>',
            "https://html.duckduckgo.com/html/",
        ),
    )
    rows, source = j1_fetch.search_public("public topic", searxng_url="http://127.0.0.1:8080")
    assert source == "duckduckgo"
    assert rows == [
        {
            "url": "https://example.org/second",
            "title": "Another public report",
            "snippet": "",
            "source": "duckduckgo",
            "engines": ["duckduckgo"],
            "source_class": "unknown",
            "source_tier": "unclassified",
            "source_basis": "fallback:unclassified",
            "search_rank": 1,
        }
    ]


def test_search_fallback_obeys_one_budget_through_robots(monkeypatch):
    now = 100.0
    query = "public technical query"
    calls = []

    def searxng(value, _base_url):
        nonlocal now
        calls.append(value)
        assert j1_fetch._SEARCH_DEADLINE.get() == 100.0 + j1_fetch.SEARCH_BUDGET_SECONDS
        now += j1_fetch._SEARXNG_ATTEMPT_SECONDS
        return []

    def robots(_url):
        nonlocal now
        assert now < 100.0 + j1_fetch.SEARCH_BUDGET_SECONDS
        now = 100.0 + j1_fetch.SEARCH_BUDGET_SECONDS
        return True, 1.0

    monkeypatch.setattr(j1_fetch.time, "monotonic", lambda: now)
    monkeypatch.setattr(j1_fetch, "_search_searxng", searxng)
    monkeypatch.setattr(j1_fetch, "_robots_policy", robots)
    monkeypatch.setattr(j1_fetch, "_request_public", lambda *_args, **_kwargs: pytest.fail("budget exhausted"))
    assert j1_fetch.search_public(query, searxng_url="http://127.0.0.1:8890") == ([], "search_timeout")
    assert calls == [f"!bing {query}", f"!yahoo {query}", query]
    assert j1_fetch._SEARCH_DEADLINE.get() is None


@pytest.mark.parametrize("stopped", [False, True])
def test_search_keeps_results_when_deadline_or_stop_prevents_fallback(monkeypatch, stopped):
    now = 100.0
    calls = []

    def searxng(value, _base_url):
        nonlocal now
        calls.append(value)
        if not stopped:
            now += j1_fetch.SEARCH_BUDGET_SECONDS
        return [{"url": "https://example.org/guide", "title": "Public technical guide", "source": "searxng"}]

    monkeypatch.setattr(j1_fetch.time, "monotonic", lambda: now)
    monkeypatch.setattr(j1_fetch, "_search_searxng", searxng)
    rows, provider = j1_fetch.search_public(
        "public technical guide", searxng_url="http://127.0.0.1:8890", stop_requested=lambda: stopped and bool(calls)
    )
    assert provider == ("search_interrupted" if stopped else "searxng")
    assert [(row["url"], row["engines"]) for row in rows] == [("https://example.org/guide", ["bing"])]
    assert calls == ["!bing public technical guide"]


def test_search_aggregates_bing_and_yahoo_without_legacy_engines(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def engine_results(query: str, _base_url: str) -> list[dict[str, str]]:
        calls.append(query)
        if query.startswith("!bing "):
            return [{"url": "https://www.ford.com/brake-pads", "title": "Brake pads operation", "source": "searxng"}]
        if query.startswith("!yahoo "):
            return [
                {"url": "https://yahoo.example.org/brake-pads", "title": "Brake pads operation", "source": "searxng"}
            ]
        pytest.fail("legacy SearXNG engine was queried")

    monkeypatch.setattr(j1_fetch, "_search_searxng", engine_results)
    monkeypatch.setattr(
        j1_fetch,
        "_request_public",
        lambda *_args, **_kwargs: pytest.fail("public fallback should not run after Bing succeeds"),
    )
    rows, source = j1_fetch.search_public("brake pads operation technical guide", searxng_url="http://127.0.0.1:8080")
    assert source == "searxng"
    assert {row["url"]: row["engines"] for row in rows} == {
        "https://www.ford.com/brake-pads": ["bing"],
        "https://yahoo.example.org/brake-pads": ["yahoo"],
    }
    assert calls == [
        "!bing brake pads operation technical guide",
        "!yahoo brake pads operation technical guide",
    ]
    assert j1_fetch._relevant_search_results(
        "тормозные колодки устройство",
        [{"url": "https://example.org/article", "title": "Устройство тормозных колодок"}],
    )


def test_search_uses_yahoo_when_bing_has_no_relevant_results(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def engine_results(query: str, _base_url: str) -> list[dict[str, str]]:
        calls.append(query)
        if query.startswith("!bing "):
            return [{"url": "https://example.org/unrelated", "title": "Unrelated page", "source": "searxng"}]
        if query.startswith("!yahoo "):
            return [
                {"url": "https://example.org/rfc-2606", "title": "RFC 2606 reserved DNS names", "source": "searxng"}
            ]
        if query == "RFC 2606 reserved DNS names":
            return []
        pytest.fail("legacy SearXNG engine was queried")

    monkeypatch.setattr(j1_fetch, "_search_searxng", engine_results)
    monkeypatch.setattr(
        j1_fetch,
        "_request_public",
        lambda *_args, **_kwargs: pytest.fail("public fallback should not run after Yahoo succeeds"),
    )
    rows, source = j1_fetch.search_public("RFC 2606 reserved DNS names", searxng_url="http://127.0.0.1:8080")
    assert source == "searxng"
    assert [row["url"] for row in rows] == ["https://example.org/rfc-2606"]
    assert rows[0]["engines"] == ["yahoo"]
    assert calls == [
        "!bing RFC 2606 reserved DNS names",
        "!yahoo RFC 2606 reserved DNS names",
        "RFC 2606 reserved DNS names",
    ]


def test_search_uses_searxng_defaults_then_filters_and_ranks(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def engine_results(query: str, _base_url: str) -> list[dict[str, str]]:
        calls.append(query)
        if query.startswith("!bing "):
            return []
        if query.startswith("!yahoo "):
            raise ValueError("searxng_failed")
        return [
            {"url": "https://example.org/unrelated", "title": "Unrelated page", "source": "searxng"},
            {"url": "https://example.org/brakes", "title": "Brake pads operation", "source": "searxng"},
        ]

    monkeypatch.setattr(j1_fetch, "_search_searxng", engine_results)
    monkeypatch.setattr(
        j1_fetch,
        "_request_public",
        lambda *_args, **_kwargs: pytest.fail("public fallback should not run after SearXNG succeeds"),
    )
    query = "brake pads operation"
    rows, source = j1_fetch.search_public(query, searxng_url="http://127.0.0.1:8080")

    assert calls == [f"!bing {query}", f"!yahoo {query}", query]
    assert source == "searxng"
    assert [(row["url"], row["engines"], row["search_rank"]) for row in rows] == [
        ("https://example.org/brakes", ["searxng_default"], 1)
    ]


def test_search_reports_unavailable_when_all_engines_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def engine_results(query: str, _base_url: str) -> list[dict[str, str]]:
        calls.append(query)
        return [{"url": "https://example.org/roblox", "title": "Roblox download", "source": "searxng"}]

    monkeypatch.setattr(j1_fetch, "_search_searxng", engine_results)
    monkeypatch.setattr(j1_fetch, "_robots_policy", lambda _url: (False, 1.0))
    rows, source = j1_fetch.search_public("brake pads operation", searxng_url="http://127.0.0.1:8080")
    assert rows == [] and source == "search_unavailable"
    assert calls == ["!bing brake pads operation", "!yahoo brake pads operation", "brake pads operation"]


def test_stage1_url_aware_input_accepts_bulletin_but_rejects_vin_url() -> None:
    bulletin = "https://static.nhtsa.gov/odi/tsbs/2014/SB-10063500-2280.pdf"
    assert j1.start_research("Public bulletin evidence", [bulletin], max_pages=1)["ok"]
    vin_url = "https://example.org/vehicle/ZZZ00000000000000/report.pdf"
    assert not j1.start_research("Public bulletin evidence", [vin_url], max_pages=1)["ok"]


def test_stage1_exact_duplicate_links_to_first_fetched_source(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = ["https://example.org/first", "https://example.net/exact-copy"]
    body = "technical steering report " * 120
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda _query, **_kwargs: ([{"url": url, "title": url, "source": "searxng"} for url in urls], "searxng"),
    )
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda url, **_kwargs: {"ok": True, "url": url, "title": url, "kind": "html", "text": body},
    )
    job_id = j1.start_research("Public steering evidence", ["steering rack report"], max_pages=3)["job_id"]
    j1.run_worker(once=True)
    results = j1.research_results(job_id)["results"]
    primary = next(item for item in results if item["status"] == "fetched")
    duplicate = next(item for item in results if item["status"] == "duplicate")
    assert duplicate["duplicate_of"] == primary["document_id"]
    assert duplicate["duplicate"]["kind"] == "exact"
    assert duplicate["duplicate"]["similarity"] == 1.0


def test_browser_attempt_budget_is_enforced_per_job(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = [f"https://example.org/dynamic/{index}" for index in range(j1.MAX_BROWSER_PAGES + 1)]
    batch_size = j1_fetch.MAX_SEARCH_RESULTS
    batches = {
        f"public dynamic material {start}": urls[start : start + batch_size]
        for start in range(0, len(urls), batch_size)
    }
    attempts: list[bool] = []
    monkeypatch.setattr(
        j1,
        "search_public",
        lambda query, **_kwargs: (
            [{"url": url, "title": url, "source": "searxng"} for url in batches[query]],
            "searxng",
        ),
    )

    def dynamic_fetch(_url: str, *, allow_browser: bool, allow_large_pdf: bool) -> dict[str, object]:
        assert allow_large_pdf
        attempts.append(allow_browser)
        return {
            "ok": False,
            "error": "browser_unavailable" if allow_browser else "browser_limit_reached",
            "extraction_method": "browser_dom" if allow_browser else "html_text",
        }

    monkeypatch.setattr(j1, "fetch_document", dynamic_fetch)
    job_id = j1.start_research("Public dynamic material", list(batches), max_pages=len(urls))["job_id"]
    j1.run_worker(once=True)
    status = j1.research_status(job_id)
    assert attempts == [True] * j1.MAX_BROWSER_PAGES + [False]
    assert status["browser_pages_attempted"] == j1.MAX_BROWSER_PAGES
    assert status["browser_pages_remaining"] == 0
    assert {item["reason"] for item in status["page_failures"]} == {"browser_unavailable", "browser_limit_reached"}


@pytest.fixture
def j1003_offline(tmp_path, monkeypatch):
    from autostop_manager import j1_vin_store

    monkeypatch.setenv("AUTOSTOP_J1_CACHE_DIR", str(tmp_path))
    monkeypatch.delenv("AUTOSTOP_J1_SEARXNG_URL", raising=False)
    monkeypatch.setattr(j1, "_STOP", False)
    monkeypatch.setattr(j1, "_vin_api", lambda _job_id: None)
    monkeypatch.setattr(j1_vin_store, "prune", lambda: None)


def _j1003_legacy_document():
    created = j1.start_research("Public technical evidence", ["initial ordinary query"], max_pages=3)
    assert created["ok"], created
    job_id = created["job_id"]
    document_id = "0" * 31 + "1"
    url = "https://example.org/legacy-document"
    with j1._db() as connection:
        connection.execute(
            "INSERT INTO documents(id,job_id,url,status,body,created_at) VALUES(?,?,?,?,?,?)",
            (document_id, job_id, url, "fetched", "Legacy public technical text", j1._utcnow()),
        )
        connection.execute("UPDATE queries SET status='done' WHERE job_id=?", (job_id,))
        connection.execute("UPDATE jobs SET status='completed' WHERE id=?", (job_id,))
        connection.commit()
    return job_id, document_id, url


def _claimed_public_document():
    created = j1.start_research("Synthetic document completion", ["public document evidence"])
    job_id = created["job_id"]
    document_id = "0" * 31 + "1"
    url = "https://example.org/public-document"
    with j1._db() as conn:
        conn.execute("UPDATE queries SET status='done' WHERE job_id=?", (job_id,))
        conn.execute(
            "INSERT INTO documents(id,job_id,url,created_at) VALUES(?,?,?,?)",
            (document_id, job_id, url, j1._utcnow()),
        )
        conn.commit()
        assert j1._claim_job(conn) == job_id
    return job_id, document_id


def test_document_completion_serializes_cancel_with_result_write(j1003_offline, monkeypatch):
    job_id, document_id = _claimed_public_document()
    completion_checked = Event()
    release_completion = Event()
    cancel_started = Event()
    fetched = Event()
    transaction = []
    order = []
    connect = sqlite3.connect

    class StatusRow:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            cursor = super().execute(sql, *args, **kwargs)
            if current_thread().name != "j1-document-completion" or not fetched.is_set():
                return cursor
            if not completion_checked.is_set() and sql.startswith(("SELECT status FROM jobs", "SELECT 1 FROM jobs")):
                row = cursor.fetchone()
                cursor.close()
                transaction.append(self.in_transaction)
                completion_checked.set()
                assert release_completion.wait(5)
                return StatusRow(row)
            if sql.startswith("INSERT INTO documents_fts"):
                order.append("document_written")
            return cursor

    def fetch(url, **_kwargs):
        fetched.set()
        return {"ok": True, "url": url, "kind": "html", "text": "Synthetic public document"}

    def worker():
        current_thread().name = "j1-document-completion"
        j1._work_job(job_id)

    def cancel():
        cancel_started.set()
        receipt = j1.research_cancel(job_id)
        order.append("cancel_acknowledged")
        return receipt

    monkeypatch.setattr(
        sqlite3, "connect", lambda *args, **kwargs: connect(*args, **kwargs, factory=ObservedConnection)
    )
    monkeypatch.setattr(j1, "fetch_document", fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(worker)
        try:
            assert completion_checked.wait(2)
            cancellation = pool.submit(cancel)
            assert cancel_started.wait(2)
            if not transaction[0]:
                assert cancellation.result(timeout=3)["status"] == "cancelled"
        finally:
            release_completion.set()
        running.result(timeout=3)
        assert cancellation.result(timeout=3)["ok"]
    assert order == ["document_written", "cancel_acknowledged"]
    with j1._db() as conn:
        assert conn.execute("SELECT status FROM documents WHERE id=?", (document_id,)).fetchone()[0] == "fetched"


def test_document_completion_rechecks_cancel_after_corpus_pruning(j1003_offline, monkeypatch):
    job_id, document_id = _claimed_public_document()
    pruned = False

    def prune(conn):
        nonlocal pruned
        conn.commit()
        assert j1.research_cancel(job_id)["status"] == "cancelled"
        pruned = True

    monkeypatch.setattr(j1, "MAX_CORPUS_BYTES", 1_000)
    monkeypatch.setattr(j1, "_cache_size", lambda: 0 if pruned else 1_000)
    monkeypatch.setattr(j1, "_prune", prune)
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda url, **_kwargs: {
            "ok": True,
            "url": url,
            "kind": "html",
            "text": "Synthetic public document",
            "browser_attempted": True,
        },
    )
    j1._work_job(job_id)
    with j1._db() as conn:
        row = conn.execute("SELECT body,browser_attempted FROM documents WHERE id=?", (document_id,)).fetchone()
        assert tuple(row) == ("", 1)
        assert conn.execute("SELECT 1 FROM documents_fts WHERE document_id=?", (document_id,)).fetchone() is None
    assert pruned


def test_j1003_migration_commits_backfill_before_domain_transaction(j1003_offline):
    _job_id, document_id, url = _j1003_legacy_document()
    with j1._db() as connection:
        assert not connection.in_transaction
        connection.execute("BEGIN IMMEDIATE")
        assert connection.execute("SELECT canonical_url FROM documents WHERE id=?", (document_id,)).fetchone()[0] == url
        connection.rollback()
    with j1._db(readonly=True) as connection:
        assert connection.execute("SELECT canonical_url FROM documents WHERE id=?", (document_id,)).fetchone()[0] == url


def test_j1003_new_job_is_admitted_after_legacy_backfill(j1003_offline):
    _job_id, document_id, url = _j1003_legacy_document()
    created = j1.start_research("Another public technical question", ["another ordinary query"], max_pages=3)
    assert created["ok"], created
    assert created["status"] == "queued"
    with j1._db(readonly=True) as connection:
        assert connection.execute("SELECT canonical_url FROM documents WHERE id=?", (document_id,)).fetchone()[0] == url


@pytest.mark.parametrize("control", ["cancel", "add_queries"])
def test_j1003_completion_preserves_concurrent_control(j1003_offline, monkeypatch, control):
    created = j1.start_research("Public technical evidence", ["initial ordinary query"], max_pages=3)
    job_id = created["job_id"]
    with j1._db() as connection:
        connection.execute("UPDATE queries SET status='done' WHERE job_id=?", (job_id,))
        connection.commit()
        assert j1._claim_job(connection) == job_id
    observed = Event()
    release = Event()
    control_started = Event()
    transactions = []
    connect = sqlite3.connect
    calls = []
    followup = "accepted public followup"

    class ObservedRow:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            cursor = super().execute(sql, *args, **kwargs)
            if current_thread().name == "j1-completion-reader" and sql.startswith(
                "SELECT id,url FROM documents WHERE job_id="
            ):
                row = cursor.fetchone()
                cursor.close()
                assert row is None
                transactions.append(self.in_transaction)
                observed.set()
                assert release.wait(5), "synthetic completion reader was not released"
                return ObservedRow(row)
            return cursor

    monkeypatch.setattr(
        sqlite3, "connect", lambda *args, **kwargs: connect(*args, **kwargs, factory=ObservedConnection)
    )

    def search(query, **_kwargs):
        calls.append(query)
        return (
            [{"url": "https://example.org/followup", "title": "Followup material", "source": "synthetic"}],
            "synthetic",
        )

    monkeypatch.setattr(j1, "search_public", search)
    monkeypatch.setattr(
        j1,
        "fetch_document",
        lambda url, **_kwargs: {
            "ok": True,
            "url": url,
            "title": "Public followup material",
            "kind": "html",
            "text": "Public technical evidence retained after an accepted followup.",
        },
    )

    def worker():
        current_thread().name = "j1-completion-reader"
        j1._work_job(job_id)

    def apply_control():
        current_thread().name = "j1-completion-control"
        control_started.set()
        if control == "cancel":
            return j1.research_cancel(job_id)
        return j1.research_add_queries(job_id, [followup])

    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(worker)
        try:
            assert observed.wait(2)
            controlled = pool.submit(apply_control)
            assert control_started.wait(2)
            if not transactions[0]:
                # Before the fix, finish the control write between the queue
                # read and completion update. When a transaction owns the
                # SQLite lock, release it before awaiting the other writer.
                controlled.result(timeout=3)
        finally:
            release.set()
        running.result(timeout=3)
        receipt = controlled.result(timeout=3)
    assert receipt["ok"], receipt
    status = j1.research_status(job_id)
    if control == "cancel":
        assert receipt["status"] in {"cancelled", "completed"}
        assert status["status"] == receipt["status"]
        assert calls == []
        return
    assert receipt["added"] == 1
    assert status["queries_total"] == 2
    with j1._db() as connection:
        pending = connection.execute(
            "SELECT COUNT(*) FROM queries WHERE job_id=? AND status='pending'", (job_id,)
        ).fetchone()[0]
    assert not (status["status"] == "completed" and pending)
    if status["status"] == "queued":
        with j1._db() as connection:
            assert j1._claim_job(connection) == job_id
        j1._work_job(job_id)
    assert calls == [followup]
    final = j1.research_status(job_id)
    assert final["status"] == "completed"
    assert final["queries_done"] == 2
    assert final["pages_fetched"] == 1


def _j1003_report_fixture(urls, *, canonical_urls=None, cohort_urls=(), excluded_urls=()):
    context = {"make": "Lexus", "model": "RX200T", "engine": "8AR-FTS", "system": "fuel injection"}
    created = j1.start_research("Investigate public technical evidence", automotive_context=context)
    assert created["ok"], created
    with j1._db() as connection:
        for index, url in enumerate(urls):
            canonical = canonical_urls[index] if canonical_urls else j1._canonical_url(url)
            classification = j1.classify_source(canonical, title="Service manual", kind="pdf")
            body = "Lexus RX200T 8AR-FTS fuel injection public technical reference " + str(index)
            if url in cohort_urls:
                body += ". The study found fuel injection leakage in 12 of 100 vehicles."
            if url in excluded_urls:
                body += ". This bulletin excludes Lexus RX200T vehicles."
            connection.execute(
                "INSERT INTO documents(id,job_id,url,canonical_url,title,kind,status,body,source_class,source_basis,"
                "source_tier,created_at,retrieved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"{index + 1:032x}",
                    created["job_id"],
                    url,
                    canonical,
                    "Service manual",
                    "pdf",
                    "fetched",
                    body,
                    classification.source_class,
                    classification.source_basis,
                    classification.source_tier,
                    j1._utcnow(),
                    j1._utcnow(),
                ),
            )
        connection.execute("UPDATE queries SET status='done' WHERE job_id=?", (created["job_id"],))
        connection.execute("UPDATE jobs SET status='completed' WHERE id=?", (created["job_id"],))
        connection.commit()
    report = j1.research_report(created["job_id"])
    assert report["ok"], report
    return report["report"]


@pytest.mark.parametrize(
    "urls,canonical_urls",
    [
        (["https://static.nhtsa.gov/a.pdf", "https://www.nhtsa.gov/b.pdf"], None),
        (
            ["https://redirect-one.example/a.pdf", "https://redirect-two.example/b.pdf"],
            ["https://static.nhtsa.gov/a.pdf", "https://www.nhtsa.gov/b.pdf"],
        ),
        (["https://static.nhtsa.gov/a.pdf", "https://www.safercar.gov/b.pdf"], None),
        (["https://techinfo.toyota.com/a.pdf", "https://www.toyota-tech.eu/b.pdf"], None),
    ],
)
def test_j1003_report_groups_source_authority_aliases(j1003_offline, urls, canonical_urls):
    report = _j1003_report_fixture(urls, canonical_urls=canonical_urls)
    assert report["evidence_confidence"]["independent_domains"] == 1
    assert report["evidence_confidence"]["level"] == "moderate"
    assert report["evidence_confidence"]["source_tiers"]["A"] == 2


def test_j1003_report_keeps_qualified_exclusion_in_source_shortlist(j1003_offline):
    urls = [f"https://static.nhtsa.gov/docs/{index:02}.pdf" for index in range(21)]
    excluded = urls[-1]
    report = _j1003_report_fixture(urls, excluded_urls={excluded})
    assert len(report["sources"]) == 20
    restriction = next(source for source in report["sources"] if source["url"] == excluded)
    assert restriction["applicability"] in {"conflict", "excluded"}
    assert any(item["kind"] == "exclusion" for item in restriction["applicability_evidence"])
    assert "qualified_source_scope_limits" in {item["code"] for item in report["limitations"]}


def test_j1003_report_does_not_promote_unknown_manual_provenance(j1003_offline):
    urls = [
        "https://unknown-upload.example/a-service-manual.pdf",
        "https://another-upload.example/b-service-manual.pdf",
    ]
    assert all(j1.classify_source(url, title="Service manual", kind="pdf").source_tier == "B" for url in urls)
    report = _j1003_report_fixture(urls, cohort_urls=urls)
    assert report["evidence_confidence"]["level"] == "low"
    assert report["frequency"]["status"] == "not_measured"
    assert {source["source_tier"] for source in report["sources"]} == {"D"}
    assert {source["source_basis"] for source in report["sources"]} == {"heuristic:technical_pdf"}
    assert all(source["source_tier_basis"] != "discovery_registry" for source in report["sources"])
    assert report["fitment_confirmed"] is False
    assert report["crm_written"] is False


def test_j1003_report_preserves_checked_manufacturer_evidence(j1003_offline):
    urls = ["https://www.denso.com/a.pdf", "https://bosch.com/b.pdf"]
    report = _j1003_report_fixture(urls, cohort_urls=urls)
    assert report["evidence_confidence"]["independent_domains"] == 2
    assert report["evidence_confidence"]["level"] == "high"
    assert report["frequency"]["status"] == "measured_in_source"
    assert {source["source_tier"] for source in report["sources"]} == {"B"}
    assert all(source["source_basis"].startswith("registry:technical:") for source in report["sources"])


def test_report_finds_qualified_measurements_beyond_the_displayed_sources(j1003_offline):
    urls = [f"https://static.nhtsa.gov/bulletin-{index:02}.pdf" for index in range(21)]
    last = urls[-1]
    report = _j1003_report_fixture(urls, cohort_urls=[last])
    assert last not in {source["url"] for source in report["sources"]}
    assert report["frequency"]["status"] == "measured_in_source"
    assert report["frequency"]["measurements"][0]["source_url"] == last
