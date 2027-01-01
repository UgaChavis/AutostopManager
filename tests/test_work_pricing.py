from __future__ import annotations

import json

import pytest

from autostop_manager import config, work_pricing
from autostop_manager.work_pricing import estimate_repair_work_cost


def test_duplicate_operation_is_not_added_to_estimated_total_twice():
    operation = "замена рулевой рейки"
    common = {
        "vehicle": "SYNTHETIC sedan",
        "chassis": "DEMO-FRAME",
        "quotes_json": {
            "quotes": [
                {
                    "source": f"synthetic-{index}",
                    "city": "Красноярск",
                    "operation_name": operation,
                    "price_rub": price,
                    "includes_parts": False,
                    "confidence": "medium",
                }
                for index, price in enumerate([4000, 4500, 5000])
            ]
        },
        "auto_research": False,
        "use_internal_experience": False,
    }
    single = estimate_repair_work_cost(work_items=[operation], **common)
    duplicate = estimate_repair_work_cost(work_items=[operation, operation], **common)
    assert duplicate["total_works_rub"] == single["total_works_rub"] == 6500
    assert len(duplicate["normalized_operations"]) == 1
    assert duplicate["recommended_total_works_rub"] == single["recommended_total_works_rub"] == 6500


@pytest.mark.parametrize(
    "items",
    [
        ["замена левого переднего амортизатора", "замена правого переднего амортизатора"],
        ["замена передних колодок", "замена задних колодок"],
        ["замена рулевой рейки", "снятие рулевой рейки"],
    ],
)
def test_distinct_position_or_scope_keeps_separate_estimate_operations(items):
    response = estimate_repair_work_cost(
        vehicle="SYNTHETIC sedan", work_items=items, auto_research=False, use_internal_experience=False
    )
    assert len(response["normalized_operations"]) == 2


def test_internal_experience_uses_persistent_data_root_across_releases(tmp_path, monkeypatch):
    persistent_data = tmp_path / "persistent-data"
    private_knowledge = persistent_data / "private_knowledge"
    private_knowledge.mkdir(parents=True)
    payload = {"schema_version": work_pricing.LABOR_EXPERIENCE_SCHEMA, "labor_baselines": []}
    (private_knowledge / "service_labor_experience.json").write_text(json.dumps(payload), encoding="utf-8")
    db_path = persistent_data / "manager.sqlite3"
    monkeypatch.setenv("AUTOSTOP_MANAGER_DB", str(db_path))

    for release in ("release-one", "release-two"):
        release_root = tmp_path / release
        release_root.mkdir()
        monkeypatch.setattr(config, "PROJECT_ROOT", release_root)
        assert work_pricing._load_labor_experience() == payload
        assert not (release_root / "data").exists()

    assert not db_path.exists()


def test_internal_experience_explicit_fixture_path_overrides_runtime_data(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOSTOP_MANAGER_DB", str(tmp_path / "other-data" / "manager.sqlite3"))
    fixture = tmp_path / "experience.json"
    payload = {"schema_version": work_pricing.LABOR_EXPERIENCE_SCHEMA, "labor_baselines": []}
    fixture.write_text(json.dumps(payload), encoding="utf-8")

    assert work_pricing._load_labor_experience(fixture) == payload


@pytest.mark.parametrize(
    "body",
    ["{", "[]", '{"schema_version":"wrong"}', '{"price":' + "9" * 5_000 + "}", "[" * 20_000 + "0" + "]" * 20_000],
    ids=["invalid-json", "wrong-shape", "wrong-schema", "integer-limit", "nesting-limit"],
)
def test_internal_experience_invalid_optional_aggregate_is_unavailable(tmp_path, monkeypatch, body):
    monkeypatch.setenv("AUTOSTOP_MANAGER_DB", str(tmp_path / "manager.sqlite3"))
    private = tmp_path / "private_knowledge"
    private.mkdir()
    (private / "service_labor_experience.json").write_text(body, encoding="utf-8")

    assert work_pricing._load_labor_experience() is None


def test_internal_experience_missing_optional_aggregate_does_not_create_data(tmp_path, monkeypatch):
    data_root = tmp_path / "missing-data"
    monkeypatch.setenv("AUTOSTOP_MANAGER_DB", str(data_root / "manager.sqlite3"))

    assert work_pricing._load_labor_experience() is None
    assert not data_root.exists()


@pytest.mark.parametrize("escape", ["directory", "file", "loop"])
def test_internal_experience_default_path_cannot_escape_private_data(tmp_path, monkeypatch, escape):
    data_root = tmp_path / "persistent-data"
    data_root.mkdir()
    monkeypatch.setenv("AUTOSTOP_MANAGER_DB", str(data_root / "manager.sqlite3"))
    outside = tmp_path / "unrelated-data"
    outside.mkdir()
    payload = {"schema_version": work_pricing.LABOR_EXPERIENCE_SCHEMA, "labor_baselines": []}
    other = outside / "service_labor_experience.json"
    other.write_text(json.dumps(payload), encoding="utf-8")
    private = data_root / "private_knowledge"
    if escape == "directory":
        private.symlink_to(outside, target_is_directory=True)
    else:
        private.mkdir()
        link = private / "service_labor_experience.json"
        link.symlink_to(link if escape == "loop" else other)

    assert work_pricing._load_labor_experience() is None


def test_internal_experience_accepts_symlink_within_private_data(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOSTOP_MANAGER_DB", str(tmp_path / "manager.sqlite3"))
    private = tmp_path / "private_knowledge"
    private.mkdir()
    payload = {"schema_version": work_pricing.LABOR_EXPERIENCE_SCHEMA, "labor_baselines": []}
    fixture = private / "current-aggregate.json"
    fixture.write_text(json.dumps(payload), encoding="utf-8")
    (private / "service_labor_experience.json").symlink_to(fixture)

    assert work_pricing._load_labor_experience() == payload


@pytest.mark.parametrize("invalid", [False, True], ids=["missing", "invalid"])
def test_optional_experience_does_not_break_public_quote_fallback(tmp_path, monkeypatch, invalid):
    monkeypatch.setenv("AUTOSTOP_MANAGER_DB", str(tmp_path / "manager.sqlite3"))
    if invalid:
        private = tmp_path / "private_knowledge"
        private.mkdir()
        (private / "service_labor_experience.json").write_text("invalid", encoding="utf-8")
    inputs = {
        "vehicle": "Synthetic sedan",
        "work_items": ["замена рулевой рейки"],
        "quotes_json": {"quotes": [_quote("source-a", 4000), _quote("source-b", 4500), _quote("source-c", 5000)]},
        "auto_research": False,
    }

    with_optional = estimate_repair_work_cost(**inputs, use_internal_experience=True)
    without_optional = estimate_repair_work_cost(**inputs, use_internal_experience=False)

    assert with_optional["ok"] is True
    assert with_optional["pricing_basis"]["internal_experience_available"] is False
    assert with_optional["autostop_price_rub"] == without_optional["autostop_price_rub"]
    selected = with_optional["operation_estimates"][0]
    assert selected["autostop_price_rub"] == without_optional["operation_estimates"][0]["autostop_price_rub"]
    assert selected["autostop_price_rub"] is not None
    assert selected["sample"]["valid_count"] == 3
    assert not (tmp_path / "manager.sqlite3").exists()


def _quote(source: str, price: int, operation: str = "замена рулевой рейки", city: str = "Красноярск"):
    return {
        "source": source,
        "city": city,
        "operation_name": operation,
        "price_rub": price,
        "includes_parts": False,
        "captured_at": "2026-05-21",
        "confidence": "medium",
    }


def _labor_time(source: str, hours: float, operation: str = "замена рулевой рейки"):
    return {
        "source": source,
        "operation_name": operation,
        "hours": hours,
        "public_source": True,
        "captured_at": "2026-05-21",
        "confidence": "medium",
    }


@pytest.mark.parametrize(
    ("hours", "expected_hours", "expected_price"),
    [
        ([1, 1, 1.2, 1.66], 1.22, 4900),
        ([1, 1.1, 1.3, 1.66], 1.26, 5000),
        ([1, 1.23], 1.12, 4500),
        ([1, 1.33], 1.16, 4600),
        ([3.75, 4.5], 4.12, 16500),
    ],
)
def test_hourly_estimate_uses_decimal_hundredths_in_any_input_order(hours, expected_hours, expected_price):
    rows = [_labor_time(f"synthetic-{i}", value, operation="замена свечей") for i, value in enumerate(hours)]
    for sample in (rows, rows[::-1], rows[1:] + rows[:1]):
        result = estimate_repair_work_cost(
            vehicle="SYNTHETIC sedan",
            work_items=["замена свечей"],
            quotes_json={"labor_time_sample": sample},
            auto_research=False,
            use_internal_experience=False,
        )
        assert result["labor_time_average_hours"] == expected_hours
        assert result["operation_estimates"][0]["pricing_formula"]["average_hours"] == expected_hours
        assert result["recommended_total_works_rub"] == expected_price


@pytest.mark.parametrize("value", [[1, 1.23], "1–1,23 ч", "от 1 до 1,23 ч"])
def test_labor_range_uses_the_same_rounding_as_two_endpoints(value):
    assert work_pricing._coerce_hours(value, range_field=True) == (1.12, [1.0, 1.23])


@pytest.mark.parametrize("envelope", [False, True])
@pytest.mark.parametrize(
    "observed_year,requested_year,accepted",
    [
        (2000, 2025, False),
        ("2000", "2025", False),
        (False, 2025, False),
        (2025, 2025, True),
        ("2025", 2025, True),
        (2025, "2025", True),
        (" 2025 ", 2025, True),
        (None, 2025, True),
        ("", 2025, True),
        (2000, None, True),
    ],
)
def test_ready_price_evidence_checks_known_year_without_acquisition(
    monkeypatch, envelope, observed_year, requested_year, accepted
):
    from autostop_manager.automotive_contracts import result

    def denied(*args, **kwargs):
        raise AssertionError("ready evidence attempted hidden acquisition")

    monkeypatch.setattr(work_pricing, "_load_labor_experience", denied)
    monkeypatch.setattr(work_pricing, "collect_public_work_pricing_research", denied)
    evidence = {
        "work_items": ["замена рулевой рейки"],
        "observations": [_quote(f"source-{index}", 4000 + index * 500) for index in range(3)],
        "labor": [],
        "vehicle_context": {"make": "DEMO", "year": observed_year},
    }
    if envelope:
        evidence = result("collect_work_price_evidence", "success", evidence)
    estimated = estimate_repair_work_cost(
        make="DEMO", year=requested_year, work_items=["замена рулевой рейки"], price_evidence=evidence
    )
    assert estimated["ok"] is accepted
    if accepted:
        assert estimated["vehicle_context"]["year"] == requested_year
        assert estimated["operation_estimates"][0]["autostop_price_rub"] == 6500
        assert estimated["operation_estimates"][0]["sample"]["valid_count"] == 3
    else:
        assert estimated["error"] == "ready_price_context_mismatch"
        assert estimated["execution"]["network_calls"] == 0


def test_shared_brake_adjective_does_not_match_a_different_operation():
    result = estimate_repair_work_cost(
        vehicle="Synthetic sedan",
        vin="SYN00000000000000",
        work_items=["замена тормозных колодок"],
        quotes_json={
            "quotes": [
                _quote("sto-a", 4000, operation="замена тормозных дисков"),
                _quote("sto-b", 5000, operation="замена тормозных дисков"),
                _quote("sto-c", 6000, operation="замена тормозных дисков"),
            ],
            "labor_time_sample": [
                _labor_time("time-a", 2, operation="замена тормозных дисков"),
                _labor_time("time-b", 3, operation="замена тормозных дисков"),
            ],
        },
        auto_research=False,
        use_internal_experience=False,
    )

    operation = result["operation_estimates"][0]
    assert operation["sample"]["raw_matched_count"] == 0
    assert operation["labor_time_analysis"]["valid_count"] == 0
    assert result["total_works_rub"] is None
    assert result["recommended_total_works_rub"] is None


def test_one_labor_time_source_is_low_confidence():
    result = estimate_repair_work_cost(
        vehicle="Synthetic sedan",
        work_items=["замена рулевой рейки"],
        quotes_json={
            "quotes": [_quote("source-a", 4000), _quote("source-b", 4500), _quote("source-c", 5000)],
            "labor_time_sample": [_labor_time("only-time-source", 1.0)],
        },
        auto_research=False,
        use_internal_experience=False,
    )
    analysis = result["operation_estimates"][0]["labor_time_analysis"]
    assert analysis["source_count"] == 1
    assert analysis["confidence"] == "low"


def test_same_operation_with_additional_qualifier_still_matches():
    result = estimate_repair_work_cost(
        vehicle="Synthetic sedan",
        vin="SYN00000000000000",
        work_items=["замена тормозных колодок"],
        quotes_json=[
            _quote("sto-a", 3000, operation="замена передних тормозных колодок"),
            _quote("sto-b", 4000, operation="замена передних тормозных колодок"),
            _quote("sto-c", 5000, operation="замена передних тормозных колодок"),
        ],
        auto_research=False,
        use_internal_experience=False,
    )

    assert result["operation_estimates"][0]["sample"]["valid_count"] == 3
    assert result["market_average_rub"] == 4000
    assert result["total_works_rub"] == 5800


@pytest.mark.parametrize("hours", ["100 ч", "120 ч", "100–120 ч"])
def test_over_limit_text_hours_cannot_activate_labor_pricing(hours):
    result = estimate_repair_work_cost(
        vehicle="Synthetic sedan",
        work_items=["замена масла"],
        quotes_json={
            "quotes": [],
            "labor_time_sample": [
                _labor_time("time-a", hours, operation="замена масла"),
                _labor_time("time-b", hours, operation="замена масла"),
            ],
        },
        auto_research=False,
        use_internal_experience=False,
    )

    assert result["labor_time_sample"]["valid_count"] == 0
    assert result["operation_estimates"][0]["pricing_method"] is None
    assert result["recommended_total_works_rub"] is None


def test_exact_work_with_public_quotes_excludes_outlier_and_applies_markup():
    result = estimate_repair_work_cost(
        vehicle="BMW X5",
        vin="WBA00000000000000",
        work_items=["поменять рулевую рейку"],
        quotes_json=[
            _quote("sto-a", 10000),
            _quote("sto-b", 11000),
            _quote("sto-c", 12000),
            _quote("sto-d", 13000),
            _quote("sto-e", 99000),
        ],
    )

    assert result["ok"] is True
    assert result["read_only"] is True
    assert result["crm_write_allowed"] is False
    assert result["normalized_operations"][0]["normalized_name"] == "замена рулевой рейки"
    assert result["operation_estimates"][0]["sample"]["valid_count"] == 4
    assert result["operation_estimates"][0]["sample"]["excluded_outliers"][0]["price_rub"] == 99000
    assert result["operation_estimates"][0]["pricing_method"] == "krasnoyarsk_market_mean"
    assert result["market_average_rub"] == 11500
    assert result["russia_average_rub"] == 11500
    assert result["autostop_price_rub"] == 16700
    assert result["confidence"] == "medium"
    assert result["labor_time_confidence"] == "blocked"
    assert result["pricing_basis"]["regional_methods"] == {
        "krasnoyarsk": "labor_only_mean_x_1_45",
        "saint_petersburg": "labor_only_mean_x_1_15",
    }
    assert result["pricing_basis"]["target_market_region"] == "krasnoyarsk"
    assert result["pricing_basis"]["regional_preference"] == ["krasnoyarsk", "saint_petersburg"]
    assert result["pricing_basis"]["methods_combined"] is False
    assert result["formula"]["krasnoyarsk_market"]["markup_multiplier"] == 1.45
    assert result["playbook"] == ".agents/skills/manage-autostop-store/SKILL.md"
    assert result["source_catalog"] == "docs/agent/automotive_sources/automotive_repair_sources_catalog.json"


def test_less_than_three_prices_returns_low_confidence_without_confident_price():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["замена свечей"],
        quotes_json=[
            _quote("sto-a", 3000, operation="замена свечей"),
            _quote("sto-b", 4000, operation="замена свечей"),
        ],
    )

    assert result["confidence"] == "low"
    assert result["russia_average_rub"] is None
    assert result["autostop_price_rub"] is None
    assert result["operation_estimates"][0]["weak_average_rub"] == 3500
    assert "regional_market_basis_or_valid_public_labor_hours" in result["missing_context"]


def test_internal_labor_snapshot_remains_a_provisional_anchor():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["диагностика ходовой"],
        auto_research=False,
        internal_experience_json={
            "schema_version": "autostop_service_labor_experience_v1",
            "labor_baselines": [
                {
                    "operation_key": "диагностика_подвески",
                    "operation_name": "диагностика подвески",
                    "category": "diagnostics",
                    "sample_count": 3,
                    "p25_rub": 900,
                    "p75_rub": 1100,
                    "recommended_anchor_rub": 1000,
                }
            ],
        },
    )

    operation = result["operation_estimates"][0]
    assert operation["internal_experience"]["available"] is True
    assert operation["recommendation_basis"] == "internal_experience_provisional"


def test_quotes_with_parts_are_excluded_from_labor_only_sample():
    result = estimate_repair_work_cost(
        vehicle="Lexus RX",
        work_items=["замена масла"],
        quotes_json=[
            _quote("sto-a", 1500, operation="замена масла"),
            _quote("sto-b", 1700, operation="замена масла"),
            _quote("sto-c", 1600, operation="замена масла"),
            {
                "source": "sto-with-parts",
                "city": "Москва",
                "operation_name": "замена масла",
                "price_rub": 8500,
                "includes_parts": True,
                "captured_at": "2026-05-21",
            },
        ],
    )

    assert result["market_sample"]["valid_count"] == 3
    assert result["market_sample"]["invalid_count"] == 1
    assert result["russia_average_rub"] == 1600
    assert result["autostop_price_rub"] == 2300


def test_quotes_without_explicit_labor_only_confirmation_are_excluded():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["замена масла"],
        quotes_json=[
            {"source": "sto-a", "operation_name": "замена масла", "price_rub": 2500},
            {"source": "sto-b", "operation_name": "замена масла", "price_rub": 3000},
            {"source": "sto-c", "operation_name": "замена масла", "price_rub": 3500},
        ],
        auto_research=False,
    )

    assert result["market_sample"]["valid_count"] == 0
    assert result["market_sample"]["invalid_count"] == 3
    assert result["autostop_price_rub"] is None
    invalid_quotes = result["operation_estimates"][0]["sample"]["invalid_quotes"]
    assert all("labor_only_not_confirmed" in quote["reasons"] for quote in invalid_quotes)


def test_complaint_without_work_is_diagnostic_first_not_final_repair_price():
    result = estimate_repair_work_cost(
        vehicle="Volkswagen Tiguan DSG",
        vin="WVG00000000000000",
        complaint="машина пинается при переключении",
        quotes_json=[
            _quote("sto-a", 2000, operation="диагностика трансмиссии"),
            _quote("sto-b", 2500, operation="диагностика трансмиссии"),
            _quote("sto-c", 3000, operation="диагностика трансмиссии"),
        ],
    )

    assert result["mode"] == "diagnostic_first"
    assert result["confidence"] == "low"
    assert result["russia_average_rub"] is None
    assert result["autostop_price_rub"] is None
    assert "confirmed_repair_work_items" in result["missing_context"]
    assert any("Не оценивать мехатроник" in action for action in result["next_actions"])


def test_public_labor_time_layer_adds_cross_check_without_changing_price_formula():
    result = estimate_repair_work_cost(
        vehicle="BMW X5",
        vin="WBA00000000000000",
        work_items=["поменять рулевую рейку"],
        quotes_json={
            "quotes": [
                _quote("sto-a", 10000),
                _quote("sto-b", 11000),
                _quote("sto-c", 12000),
            ],
            "labor_time_sample": [
                _labor_time("public-time-a", 3.5),
                _labor_time("public-time-b", 4.0),
            ],
        },
    )

    assert result["russia_average_rub"] == 11000
    assert result["autostop_price_rub"] == 16000
    assert result["operation_estimates"][0]["pricing_method"] == "krasnoyarsk_market_mean"
    assert result["labor_time_confidence"] == "medium"
    assert result["labor_time_average_hours"] == 3.75
    assert result["labor_time_cross_check"] == "ok"
    assert result["operation_estimates"][0]["labor_time_analysis"]["average_hours"] == 3.75


@pytest.mark.parametrize(
    ("city", "average", "multiplier", "expected"),
    [
        ("Санкт-Петербург", 2999, 1.15, 3400),
        ("Санкт-Петербург", 3000, 1.15, 3500),
        ("Санкт-Петербург", 3001, 1.15, 3500),
        ("Санкт-Петербург", 7000, 1.15, 8100),
        ("Санкт-Петербург", 11000, 1.15, 12700),
        ("Красноярск", 2999, 1.45, 4300),
        ("Красноярск", 3000, 1.45, 4400),
        ("Красноярск", 3001, 1.45, 4400),
    ],
)
def test_regional_markup_rounds_exact_half_steps_up(city, average, multiplier, expected):
    result = estimate_repair_work_cost(
        vehicle="SYNTHETIC sedan",
        city=city,
        work_items=["замена свечей"],
        quotes_json=[
            _quote(f"synthetic-{i}", average + delta, operation="замена свечей", city=city)
            for i, delta in enumerate((-100, 0, 100))
        ],
        auto_research=False,
        use_internal_experience=False,
    )
    operation = result["operation_estimates"][0]
    assert operation["market_average_rub"] == average
    assert operation["pricing_formula"]["multiplier"] == multiplier
    assert operation["autostop_price_rub"] == result["autostop_price_rub"] == expected
    assert result["recommended_total_works_rub"] == expected


def test_saint_petersburg_market_is_used_only_when_krasnoyarsk_has_fewer_than_three_quotes():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["замена свечей"],
        quotes_json=[
            _quote("krsk-a", 5000, operation="замена свечей"),
            _quote("krsk-b", 6000, operation="замена свечей"),
            _quote("spb-a", 10000, operation="замена свечей", city="Санкт-Петербург"),
            _quote("spb-b", 12000, operation="замена свечей", city="СПб"),
            _quote("spb-c", 14000, operation="замена свечей", city="Saint Petersburg"),
        ],
        auto_research=False,
    )

    operation = result["operation_estimates"][0]
    assert operation["pricing_method"] == "saint_petersburg_market_mean"
    assert operation["market_region"] == "saint_petersburg"
    assert operation["market_average_rub"] == 12000
    assert operation["autostop_price_rub"] == 13800
    assert operation["sample"]["regional_counts"] == {"krasnoyarsk": 2, "saint_petersburg": 3}


def test_krasnoyarsk_market_has_priority_and_pricing_methods_are_not_combined():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["замена свечей"],
        quotes_json={
            "quotes": [
                _quote("krsk-a", 9000, operation="замена свечей"),
                _quote("krsk-b", 10000, operation="замена свечей"),
                _quote("krsk-c", 11000, operation="замена свечей"),
                _quote("spb-a", 18000, operation="замена свечей", city="Санкт-Петербург"),
                _quote("spb-b", 20000, operation="замена свечей", city="Санкт-Петербург"),
                _quote("spb-c", 22000, operation="замена свечей", city="Санкт-Петербург"),
            ],
            "labor_time_sample": [
                _labor_time("public-time-a", 8, operation="замена свечей"),
                _labor_time("public-time-b", 8, operation="замена свечей"),
            ],
        },
        auto_research=False,
    )

    operation = result["operation_estimates"][0]
    assert operation["pricing_method"] == "krasnoyarsk_market_mean"
    assert operation["market_average_rub"] == 10000
    assert operation["autostop_price_rub"] == 14500
    assert operation["pricing_formula"] == {
        "basis": "arithmetic_mean(selected_city_labor_only_quotes_after_outlier_filter)",
        "multiplier": 1.45,
        "methods_combined": False,
    }
    assert result["formula"]["methods_combined"] is False


def test_saint_petersburg_target_prefers_saint_petersburg_when_both_regions_qualify():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        city="Санкт-Петербург",
        work_items=["замена свечей"],
        quotes_json=[
            _quote("krsk-a", 9000, operation="замена свечей"),
            _quote("krsk-b", 10000, operation="замена свечей"),
            _quote("krsk-c", 11000, operation="замена свечей"),
            _quote("spb-a", 18000, operation="замена свечей", city="Санкт-Петербург"),
            _quote("spb-b", 20000, operation="замена свечей", city="Санкт-Петербург"),
            _quote("spb-c", 22000, operation="замена свечей", city="Санкт-Петербург"),
        ],
        auto_research=False,
    )

    operation = result["operation_estimates"][0]
    assert operation["pricing_method"] == "saint_petersburg_market_mean"
    assert operation["market_average_rub"] == 20000
    assert operation["autostop_price_rub"] == 23000
    assert operation["regional_preference"] == ["saint_petersburg", "krasnoyarsk"]
    assert result["pricing_basis"]["target_market_region"] == "saint_petersburg"


def test_auto_research_false_keeps_offline_quote_mode_and_stable_research_keys():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["замена свечей"],
        quotes_json=[
            _quote("sto-a", 3000, operation="замена свечей"),
            _quote("sto-b", 4000, operation="замена свечей"),
            _quote("sto-c", 3500, operation="замена свечей"),
        ],
        auto_research=False,
    )

    assert result["russia_average_rub"] == 3500
    assert result["autostop_price_rub"] == 5100
    assert result["sources_checked"][0]["status"] == "disabled"
    assert result["research"]["enabled"] is False


def test_related_operations_return_overlap_adjustments():
    result = estimate_repair_work_cost(
        vehicle="Audi Q3",
        work_items=["замена опорных подшипников стоек", "снять стойку переднюю"],
        quotes_json=[
            _quote("sto-a", 5000, operation="замена опорных подшипников передних стоек"),
            _quote("sto-b", 5500, operation="замена опорных подшипников передних стоек"),
            _quote("sto-c", 6000, operation="замена опорных подшипников передних стоек"),
        ],
    )

    assert result["overlap_adjustments"]
    assert any(item["type"] == "possible_included_remove_install" for item in result["overlap_adjustments"])


def test_work_pricing_redacts_raw_vehicle_identifiers_from_output_and_research(monkeypatch):
    raw_vin = "WBA00000000000000"
    raw_chassis = "ES19999999"
    captured = {}

    def fake_research(**kwargs):
        captured["vehicle_context"] = kwargs["vehicle_context"]
        return {
            "enabled": True,
            "policy": kwargs["labor_time_policy"],
            "access_mode": "public_web_only",
            "search_queries": {"labor_prices": [], "labor_times": []},
            "quotes": [],
            "labor_time_sample": [],
            "sources_checked": [],
            "warnings": [],
        }

    monkeypatch.setattr("autostop_manager.work_pricing.collect_public_work_pricing_research", fake_research)

    result = estimate_repair_work_cost(
        vehicle=f"BMW X5 {raw_vin}",
        vin=raw_vin,
        chassis=raw_chassis,
        work_items=["замена рулевой рейки"],
    )

    rendered = json.dumps(result, ensure_ascii=False)
    research_context = json.dumps(captured["vehicle_context"], ensure_ascii=False)

    assert raw_vin not in rendered
    assert raw_chassis not in rendered
    assert raw_vin not in research_context
    assert raw_chassis not in research_context
    assert result["vehicle_context"]["vin"] == "WBA***000"
    assert result["vehicle_context"]["chassis"] == "ES1***999"
    assert result["privacy"]["raw_vehicle_identifier_redacted_from_output"] is True


def test_price_fallback_is_used_when_price_rub_is_empty():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["замена свечей"],
        quotes_json=[
            {**_quote("sto-a", 0, operation="замена свечей"), "price_rub": None, "price": 3000},
            {**_quote("sto-b", 0, operation="замена свечей"), "price_rub": None, "price": 4000},
            {**_quote("sto-c", 0, operation="замена свечей"), "price_rub": None, "price": 3500},
        ],
        auto_research=False,
    )

    assert result["market_sample"]["valid_count"] == 3
    assert result["market_sample"]["invalid_count"] == 0
    assert result["russia_average_rub"] == 3500
    assert result["autostop_price_rub"] == 5100


def test_labor_time_fallback_uses_range_or_norm_hours_when_hours_is_empty():
    result = estimate_repair_work_cost(
        vehicle="BMW X5",
        vin="WBA00000000000000",
        work_items=["поменять рулевую рейку"],
        quotes_json={
            "quotes": [
                _quote("sto-a", 10000),
                _quote("sto-b", 11000, city="Красноярск"),
                _quote("sto-c", 12000, city="Новосибирск"),
            ],
            "labor_time_sample": [
                {**_labor_time("public-time-a", 0), "hours": None, "range_hours": [3.5, 4.0]},
                {**_labor_time("public-time-b", 0), "labor_hours": None, "norm_hours": "4-5 ч"},
            ],
        },
        auto_research=False,
    )

    assert result["labor_time_sample"]["valid_count"] == 2
    assert result["labor_time_sample"]["invalid_count"] == 0
    assert result["labor_time_range_hours"] == [3.5, 5.0]
    assert result["labor_time_average_hours"] == 4.12
    operation = result["operation_estimates"][0]
    assert operation["labor_time_analysis"]["average_hours"] == 4.12
    assert operation["pricing_method"] == "public_labor_hours"
    assert operation["price_qualifier"] == "estimate"
    assert operation["market_average_rub"] is None
    assert operation["autostop_price_rub"] == 16500
    assert operation["confidence"] == "medium"
    assert operation["pricing_formula"] == {
        "basis": "valid_public_labor_hours_x_hourly_rate",
        "average_hours": 4.12,
        "hourly_rate_rub": 4000,
        "methods_combined": False,
    }
    assert result["market_average_rub"] is None
    assert result["autostop_price_rub"] == 16500


def test_labor_hour_fallback_does_not_blend_with_internal_experience():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["замена масла"],
        quotes_json={
            "quotes": [],
            "labor_time_sample": [
                _labor_time("public-time-a", 2, operation="замена масла"),
                _labor_time("public-time-b", 2, operation="замена масла"),
            ],
        },
        auto_research=False,
        internal_experience_json={
            "schema_version": "autostop_service_labor_experience_v1",
            "labor_baselines": [
                {
                    "operation_key": "замена_масла",
                    "operation_name": "замена масла",
                    "category": "general",
                    "sample_count": 10,
                    "p25_rub": 18000,
                    "p75_rub": 22000,
                    "recommended_anchor_rub": 20000,
                }
            ],
        },
    )

    operation = result["operation_estimates"][0]
    assert operation["pricing_method"] == "public_labor_hours"
    assert operation["pricing_formula"]["methods_combined"] is False
    assert operation["autostop_price_rub"] == 8000
    assert operation["recommended_price_rub"] == 8000
    assert operation["recommended_range_rub"] == [8000, 8000]
    assert operation["recommendation_basis"] == "public_labor_hours_exclusive"
    assert operation["internal_experience"]["available"] is True
    assert operation["internal_experience"]["selected"]["recommended_anchor_rub"] == 20000
    assert operation["internal_experience"]["applied_to_price"] is False
    assert "internal_closed_repair_order_experience" not in operation["evidence_source_families"]
    assert result["autostop_price_rub"] == 8000
    assert result["recommended_total_works_rub"] == 8000
    assert result["formula"]["methods_combined"] is False


def test_single_public_labor_time_row_is_about_only_and_not_a_confident_total():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["замена масла"],
        quotes_json={
            "quotes": [],
            "labor_time_sample": [_labor_time("public-time-a", 2, operation="замена масла")],
        },
        auto_research=False,
        use_internal_experience=False,
    )

    operation = result["operation_estimates"][0]
    assert operation["pricing_method"] == "public_labor_hours"
    assert operation["price_qualifier"] == "about"
    assert operation["autostop_price_rub"] == 8000
    assert operation["confidence"] == "low"
    assert result["autostop_price_rub"] is None
    assert result["total_works_rub"] is None
    assert result["confidence"] == "low"
    assert result["formula"]["public_labor_hours"]["hourly_rate_rub"] == 4000


def test_unconfirmed_public_labor_time_does_not_activate_hourly_fallback():
    result = estimate_repair_work_cost(
        vehicle="Toyota Camry",
        work_items=["замена масла"],
        quotes_json={
            "quotes": [],
            "labor_time_sample": [
                {
                    "source": "unconfirmed-time-source",
                    "operation_name": "замена масла",
                    "hours": 2,
                    "captured_at": "2026-05-21",
                    "confidence": "medium",
                }
            ],
        },
        auto_research=False,
        use_internal_experience=False,
    )

    operation = result["operation_estimates"][0]
    assert operation["pricing_method"] is None
    assert operation["autostop_price_rub"] is None
    assert result["labor_time_sample"]["valid_count"] == 0
    assert result["labor_time_sample"]["invalid_count"] == 1
    assert result["autostop_price_rub"] is None


@pytest.mark.parametrize(
    ("work_items", "quotes_json", "limit_key"),
    [
        ([f"operation {i}" for i in range(21)], None, "work_items"),
        (["x" * 241], None, "work_item_chars"),
        (["замена масла"], [_quote("fixture", 1000)] * 101, "quotes"),
        (["замена масла"], {"labor_time_sample": [_labor_time("fixture", 1)] * 101}, "labor_time_rows"),
    ],
)
def test_restored_labor_estimate_budget_fails_before_research(monkeypatch, work_items, quotes_json, limit_key):
    def unexpected_research(**kwargs):
        raise AssertionError("over-budget request must not start research")

    monkeypatch.setattr("autostop_manager.work_pricing.collect_public_work_pricing_research", unexpected_research)
    result = estimate_repair_work_cost(vehicle="Synthetic sedan", work_items=work_items, quotes_json=quotes_json)
    assert result["ok"] is False
    assert result["error"] == "invalid_input"
    assert result["limits"][limit_key] > 0


def test_restored_labor_quote_independence_prevents_single_source_price():
    result = estimate_repair_work_cost(
        vehicle="Synthetic sedan",
        work_items=["замена свечей"],
        quotes_json=[_quote("same-source", price, operation="замена свечей") for price in (3000, 3500, 4000)],
        auto_research=False,
        use_internal_experience=False,
    )
    assert result["russia_average_rub"] is None
    assert result["autostop_price_rub"] is None
    assert result["confidence"] == "low"


@pytest.mark.parametrize(
    ("requested", "historical"),
    [
        ("диагностика рулевой рейки", "замена рулевой рейки"),
        ("снятие рулевой рейки", "замена рулевой рейки"),
        ("замена пыльника заднего ШРУС", "замена пыльника переднего ШРУС"),
        ("замена пыльника левого ШРУС", "замена пыльника правого ШРУС"),
        ("замена переднего рычага", "замена передних рычагов с перепрессовкой сайлентблоков"),
        ("замена мехатроника 0AM", "замена мехатроника 0GC"),
        ("диагностика двигателя", "диагностика кондиционера"),
        ("замена масляного насоса", "ремонт масляного насоса"),
        ("замена передних колодок", "замена задних колодок"),
        ("замена передних колодок", "замена колодок"),
    ],
)
def test_history_must_match_the_requested_work_before_pricing(requested, historical):
    row = {"operation_name": historical, "sample_count": 7, "recommended_anchor_rub": 8000}
    result = estimate_repair_work_cost(
        vehicle="DEMO",
        work_items=[requested],
        auto_research=False,
        internal_experience_json={"labor_baselines": [row]},
    )
    estimate = result["operation_estimates"][0]
    assert not estimate["internal_experience"]["matches"]
    assert not estimate["internal_experience"]["applied_to_price"]
    assert result["recommended_total_works_rub"] is None
    assert result["normalized_operations"][0]["normalized_name"].casefold() == requested.casefold()
    queries = result["research"]["search_queries"]
    for group in ("labor_prices", "labor_times"):
        assert queries[group] and all(
            query.casefold().startswith(requested.casefold() + " ") for query in queries[group]
        )


def test_history_name_takes_priority_over_a_conflicting_key_and_larger_sample():
    requested = "ремонт рулевой рейки"
    wrong = {
        "operation_name": "замена рулевой рейки",
        "operation_key": "ремонт_рулевой_рейки",
        "sample_count": 30,
        "recommended_anchor_rub": 8000,
    }
    right = {"operation_name": "отремонтировать рулевую рейку", "sample_count": 3, "recommended_anchor_rub": 2300}
    evidence = {
        "work_items": [requested],
        "vehicle_context": {"make": "DEMO"},
        "observations": [],
        "provided_aggregate": {"labor_baselines": [wrong, right]},
    }
    result = estimate_repair_work_cost(make="DEMO", work_items=[requested], price_evidence=evidence)
    assert result["ok"] is True
    history = result["operation_estimates"][0]["internal_experience"]
    assert history["matches"] == [{**right, "match_score": 1.0}]
    assert history["selected"] == {**right, "match_score": 1.0}
    assert result["recommended_total_works_rub"] == 2300
    assert "match_score" not in right


def test_historical_price_cannot_turn_removal_into_replacement_or_change_market_price():
    items = ["снятие рулевой рейки", "замена рулевой рейки"]
    prices = [_quote(f"demo-{i}", 1000, operation=items[0]) for i in range(3)]
    row = {"operation_name": items[1], "sample_count": 5, "recommended_anchor_rub": 8000}
    result = estimate_repair_work_cost(
        vehicle="DEMO",
        work_items=items,
        quotes_json=prices,
        auto_research=False,
        internal_experience_json={"labor_baselines": [row]},
    )
    assert [o["normalized_name"] for o in result["normalized_operations"]] == items
    assert [change["type"] for change in result["overlap_adjustments"]] == ["possible_included_remove_install"]
    assert any("пересечения" in action for action in result["next_actions"])
    first, second = result["operation_estimates"]
    assert first["recommended_price_rub"] == first["autostop_price_rub"] == 1500
    assert first["recommendation_basis"] == "public_market_only"
    assert not first["internal_experience"]["available"]
    assert second["recommended_price_rub"] == 8000


def test_matching_historical_aliases_stay_single_and_key_only_requires_exact_name():
    data = {
        "labor_baselines": [
            {"operation_name": "диагностика подвески", "sample_count": 4, "recommended_anchor_rub": 1000},
            {"operation_key": "замена_рулевой_рейки", "sample_count": 4, "recommended_anchor_rub": 7200},
        ]
    }
    result = estimate_repair_work_cost(
        vehicle="DEMO",
        work_items=["диагностика ходовой", "диагностика подвески", "поменять рулевую рейку"],
        auto_research=False,
        internal_experience_json=data,
    )
    assert len(result["normalized_operations"]) == 2
    assert result["recommended_total_works_rub"] == 8200
    assert not result["overlap_adjustments"]


@pytest.mark.parametrize(
    ("extra", "warn"),
    [
        ("снятие и установка рулевой рейки", True),
        ("демонтаж рулевой рейки", True),
        ("установка рулевой рейки", True),
        ("установка рулевой колонки", False),
        ("проверка рулевой рейки", False),
    ],
)
def test_preserving_work_scope_keeps_the_remove_install_warning(extra, warn):
    result = estimate_repair_work_cost(
        vehicle="DEMO", work_items=[extra, "ремонт рулевой рейки"], auto_research=False, use_internal_experience=False
    )
    assert len(result["normalized_operations"]) == 2
    assert bool(result["overlap_adjustments"]) is warn
