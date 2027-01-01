"""Ambiguous public prices and durations must not become precise estimates."""

import pytest

from autostop_manager import work_pricing as pricing, work_pricing_research as research


@pytest.fixture(autouse=True)
def no_acquisition(monkeypatch):
    def denied(*_args, **_kwargs):
        raise AssertionError("unexpected external or private acquisition")

    monkeypatch.setattr(research, "urlopen", denied)
    monkeypatch.setattr(pricing, "_load_labor_experience", denied)


def estimate_snippets(text, *, title="Замена масла", kind="labor_times"):
    operation = "замена масла"
    rows = []
    for index in range(3 if kind == "labor_prices" else 2):
        row = {
            "source": f"synthetic-{index}.example",
            "url": f"https://synthetic-{index}.example/labor",
            "title": title,
            "snippet": text,
        }
        parsed, _ = research.parse_public_work_evidence(row, "норма времени", [{"normalized_name": operation}], kind)
        rows.extend(parsed)
    result = pricing.estimate_repair_work_cost(
        make="DEMO",
        work_items=[operation],
        quotes_json={"labor_time_sample": rows}
        if kind == "labor_times"
        else [research.legacy_work_evidence_row(row) for row in rows],
        auto_research=False,
        use_internal_experience=False,
    )
    return rows, result["operation_estimates"][0]


@pytest.mark.parametrize(
    "snippet",
    [
        "до 2 часов",
        "от 1 часа",
        "Норма времени: до 2 часов",
        "от 1 н/ч",
        "до 2 ч.",
        "до 2 нормо-часов",
        "до 1–2 часов",
        "от 1–2 часов",
        "от 1 до ? часов",
    ],
)
def test_one_sided_or_incomplete_time_does_not_create_a_price(snippet):
    rows, operation = estimate_snippets(snippet)
    assert not any(row["operation_name"] for row in rows)
    assert operation["labor_time_analysis"]["valid_count"] == 0
    assert operation["autostop_price_rub"] is None


@pytest.mark.parametrize("marker", ["макс.", "мин.", "максимум", "минимум", "не более", "не менее", "≥", "≤"])
@pytest.mark.parametrize("layout", ["{} 2 часа — замена масла", "замена масла — {} 2 часа", "замена масла: {} 2 часа"])
def test_bound_marker_stays_with_measurement_and_does_not_create_a_price(marker, layout):
    rows, operation = estimate_snippets(layout.format(marker), title="Прайс")
    assert rows == []
    assert operation["labor_time_analysis"]["valid_count"] == 0
    assert operation["autostop_price_rub"] is None


@pytest.mark.parametrize(
    "snippet, expected_range, price", [("2 часа", [2.0, 2.0], 8000), ("1–2 часа", [1.0, 2.0], 6000)]
)
def test_precise_time_and_complete_range_keep_operation_binding(snippet, expected_range, price):
    rows, operation = estimate_snippets(snippet)
    assert len(rows) == 2
    assert all(row["operation_name"] == "замена масла" and row["range_hours"] == expected_range for row in rows)
    assert operation["labor_time_analysis"]["valid_count"] == 2
    assert operation["autostop_price_rub"] == price


def test_unknown_endpoint_before_another_operation_does_not_bind():
    operations = [{"normalized_name": "замена масла"}, {"normalized_name": "замена свечей"}]
    row = {
        "source": "synthetic.example",
        "title": "Прайс",
        "snippet": "Замена масла: 1 час — неизвестно, замена свечей: 3 часа",
    }
    rows, _ = research.parse_public_work_evidence(row, "норма", operations, "labor_times")
    assert [(row["operation_name"], row["range_hours"]) for row in rows] == [("замена свечей", [3.0, 3.0])]


@pytest.mark.parametrize(
    "title,snippet",
    [
        ("Замена масла", "Нормо-час 1 500 ₽, только работа"),
        ("Прайс", "Замена масла: н/ч 2\u202f500 рублей, только работа"),
        ("Прайс", "Замена масла: нормочас 1.500 руб., только работа"),
    ],
)
@pytest.mark.parametrize("kind", ["labor_prices", "labor_times"])
def test_hourly_rate_cannot_supply_full_price_or_duration(title, snippet, kind):
    rows, operation = estimate_snippets(snippet + ". Красноярск", title=title, kind=kind)
    if kind == "labor_prices":
        assert rows and all(not row["operation_name"] for row in rows)
    else:
        assert rows == []
    assert operation["sample"]["valid_count"] == 0
    assert operation["labor_time_analysis"]["valid_count"] == 0
    assert operation["autostop_price_rub"] is None


@pytest.mark.parametrize("kind", ["labor_prices", "labor_times"])
@pytest.mark.parametrize("line", ["2 нормо-часа, работа 1 500 ₽", "2 н/ч — 1 500 ₽"])
def test_disjoint_duration_and_price_can_still_describe_one_operation(kind, line):
    rows, operation = estimate_snippets(line + ", только работа, Красноярск", kind=kind)
    assert rows and all(row["operation_name"] == "замена масла" for row in rows)
    if kind == "labor_prices":
        assert all(row["price_rub"] == 1500 for row in rows)
        assert operation["sample"]["valid_count"] == 3
    else:
        assert all(row["hours"] == 2 for row in rows)
        assert operation["labor_time_analysis"]["valid_count"] == 2


@pytest.mark.parametrize("kind", ["labor_prices", "labor_times"])
@pytest.mark.parametrize(
    "rate",
    [
        "1 500 ₽/1 ч.",
        "1 500 ₽ / 1 н/ч",
        "1\u202f500 руб./1 нормо-час",
        "1500р./1час",
        "1.500 рублей / 1,5 часа",
        "1 500 ₽/1–2 часа",
    ],
)
@pytest.mark.parametrize("caption", [True, False])
def test_rate_per_duration_cannot_supply_job_price_or_labor_time(kind, rate, caption):
    title = "Замена масла" if caption else "Прайс"
    snippet = rate if caption else f"Замена масла: {rate}"
    rows, operation = estimate_snippets(snippet + ", только работа, Красноярск", title=title, kind=kind)
    if kind == "labor_prices":
        assert rows and all(not row["operation_name"] and row["price_rub"] == 1500 for row in rows)
    else:
        assert rows == []
    assert operation["sample"]["valid_count"] == 0
    assert operation["labor_time_analysis"]["valid_count"] == 0
    assert operation["autostop_price_rub"] is None


@pytest.mark.parametrize("kind", ["labor_prices", "labor_times"])
def test_rate_per_duration_does_not_drop_separate_operation(kind):
    operations = [{"normalized_name": "замена масла"}, {"normalized_name": "замена свечей"}]
    row = {
        "source": "work.example",
        "url": "https://work.example/list",
        "title": "Прайс",
        "snippet": "Замена масла: 1500 ₽/1 ч., только работа; замена свечей: 2 н/ч — 3000 ₽, только работа",
    }
    rows, _ = research.parse_public_work_evidence(row, "работы", operations, kind)
    field = "price_rub" if kind == "labor_prices" else "hours"
    expected = 3000 if kind == "labor_prices" else 2
    assert [(r["operation_name"], r[field]) for r in rows if r["operation_name"]] == [("замена свечей", expected)]


@pytest.mark.parametrize(
    "amount",
    [
        "1 500 ₽?",
        "?1500 ₽",
        "1 500 рублей ?",
        "1500 руб.?!",
        "1 500 р. (?)",
        "1500 ₽ ( ? )",
        "1 500 ₽!?",
        "1500 ₽...",
        "1 500 руб...",
        "1 500 ₽ –",
        "+1500 ₽",
        "+ 1\u202f500 рублей",
    ],
)
@pytest.mark.parametrize("before", [True, False])
def test_uncertain_amount_cannot_set_the_full_labor_price(amount, before):
    text = f"только работа {amount}" if before else f"{amount}, только работа"
    rows, estimate = estimate_snippets(f"Красноярск. {text}", kind="labor_prices")
    assert len(rows) == 3
    assert all(row["price_rub"] == 1500 and not row["operation_name"] for row in rows)
    assert estimate["sample"]["valid_count"] == 0
    assert estimate["autostop_price_rub"] is None


@pytest.mark.parametrize("amount", ["1500 ₽.", "1 500 руб.", "1 500 рублей!", "1500 ₽ — 2 н/ч"])
def test_sentence_punctuation_and_separate_duration_keep_a_fixed_price(amount):
    rows, estimate = estimate_snippets(f"Красноярск. Только работа {amount}", kind="labor_prices")
    assert len(rows) == 3 and all(row["operation_name"] == "замена масла" for row in rows)
    assert estimate["sample"]["valid_count"] == 3
    assert estimate["market_average_rub"] == 1500


@pytest.mark.parametrize(
    "amount",
    ["1 500 ₽ + 2 часа", "2 н/ч + 1 500 руб.", "1 500 рублей + 2 часа", "1 500 ₽ + время выполнения 2 часа"],
)
def test_price_plus_duration_does_not_prove_the_full_charge(amount):
    text = f"Красноярск. Только работа {amount}"
    prices, estimate = estimate_snippets(text, kind="labor_prices")
    assert len(prices) == 3 and all(row["price_rub"] == 1500 and not row["operation_name"] for row in prices)
    assert estimate["sample"]["valid_count"] == 0
    times, hourly = estimate_snippets(text)
    assert len(times) == 2 and all(row["hours"] == 2 and not row["operation_name"] for row in times)
    assert hourly["labor_time_analysis"]["valid_count"] == 0
    assert hourly["autostop_price_rub"] is None


@pytest.mark.parametrize(
    "text",
    [
        "2 часа?",
        "2 н/ч (?)",
        "2 нормо-часа?",
        "1–2 часа?",
        "2 часа...",
        "норма времени 2?",
        "время выполнения 2 ч.?",
        "+ 2 часа",
        "+2 н/ч",
    ],
)
def test_uncertain_duration_cannot_supply_a_complete_labor_time(text):
    times, estimate = estimate_snippets(text)
    assert len(times) == 2 and all(not row["operation_name"] for row in times)
    assert estimate["labor_time_analysis"]["valid_count"] == 0
    assert estimate["autostop_price_rub"] is None


@pytest.mark.parametrize("text", ["2 часа!", "норма времени + 2", "норма времени + 2 ч.", "2 часа, работа 1500 ₽?"])
def test_clear_time_is_independent_of_an_unconfirmed_price(text):
    times, estimate = estimate_snippets(text)
    assert len(times) == 2 and all(row["hours"] == 2 and row["operation_name"] == "замена масла" for row in times)
    assert estimate["labor_time_analysis"]["valid_count"] == 2
    assert estimate["autostop_price_rub"] == 8000
