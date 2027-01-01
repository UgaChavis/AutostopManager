from __future__ import annotations

import pytest

from autostop_manager.work_pricing import estimate_repair_work_cost
from autostop_manager.work_pricing_research import _dedupe_quote_rows, _dedupe_rows

WORK = "замена свечей"


def _row(source, city, **details):
    return {
        "source": source,
        "url": f"https://{source}.example/Price",
        "city": city,
        "operation_name": WORK,
        **details,
    }


def _estimate(city, *, prices=(), times=()):
    return estimate_repair_work_cost(
        vehicle="SYNTHETIC sedan",
        city=city,
        work_items=[WORK],
        quotes_json={"quotes": list(prices), "labor_time_sample": list(times)},
        auto_research=False,
        use_internal_experience=False,
    )


@pytest.mark.parametrize(
    ("city", "alias"),
    [
        ("Красноярск", "г. Красноярск"),
        ("Красноярск", "Krasnoyarsk, Russia"),
        ("Санкт-Петербург", "СПб"),
        ("Санкт-Петербург", "Saint Petersburg"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_city_spelling_cannot_supply_a_third_price_or_change_the_average_time(city, alias, reverse):
    labels = [alias, city] if reverse else [city, alias]
    prices = [_row("a", label, price_rub=5000, includes_parts=False) for label in labels]
    prices.append(_row("b", city, price_rub=6000, includes_parts=False))
    times = [_row("a", label, hours=1, public_source=True, confidence="high") for label in labels]
    times.append(_row("b", city, hours=5, public_source=True, confidence="high"))

    result = _estimate(city, prices=prices, times=times)
    operation = result["operation_estimates"][0]
    assert sum(operation["sample"]["regional_counts"].values()) == 2
    assert operation["labor_time_analysis"]["valid_count"] == 2
    assert operation["labor_time_analysis"]["average_hours"] == 3
    assert result["recommended_total_works_rub"] == 12000
    assert len(_dedupe_quote_rows(prices)) == 2
    assert len(_dedupe_rows(times, ("source", "operation_name", "hours"))) == 2


@pytest.mark.parametrize("negative_first", [False, True])
@pytest.mark.parametrize("denial", [{"includes_parts": True}, {"labor_only": False}])
def test_quote_denial_survives_city_aliases_and_field_priority(negative_first, denial):
    city = "Красноярск"
    first = _row("a", city, price_rub=5000, includes_parts=False, labor_only=True)
    negative = {**first, "city": None, "region": "г. Красноярск", "city_region": "другое значение", **denial}
    pair = [negative, first] if negative_first else [first, negative]
    result = _estimate(city, prices=[*pair, {**first, "source": "b"}, {**first, "source": "c"}])
    operation = result["operation_estimates"][0]
    assert operation["sample"]["regional_counts"]["krasnoyarsk"] == 2
    assert result["recommended_total_works_rub"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"city": "Санкт-Петербург"},
        {"city": "Ачинск, Красноярский край"},
        {"city": "Красноярский край"},
        {"url": "https://a.example/price"},
        {"price_rub": 5001},
        {"source": "b"},
    ],
)
def test_city_aliases_keep_other_observations_distinct(change):
    first = _row("a", "Красноярск", price_rub=5000, includes_parts=False)
    second = {**first, "city": "г. Красноярск", "includes_parts": True, **change}
    rows = _dedupe_quote_rows([first, second])
    assert len(rows) == 2
    assert rows[0]["city"] == first["city"]
    assert rows[0]["includes_parts"] is False
