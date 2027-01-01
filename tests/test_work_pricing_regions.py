from __future__ import annotations

import pytest

from autostop_manager.work_pricing import _pricing_region, estimate_repair_work_cost
from autostop_manager.work_pricing_research import parse_public_work_evidence


@pytest.mark.parametrize(
    ("label", "region"),
    [
        ("Красноярск", "krasnoyarsk"),
        (" г.\u202fКрасноярск ", "krasnoyarsk"),
        ("г.Красноярск, Красноярский край, РФ", "krasnoyarsk"),
        ("Россия, Красноярский край, город Красноярск", "krasnoyarsk"),
        ("Krasnoyarsk, Russia", "krasnoyarsk"),
        ("Россия, Санкт-Петербург", "saint_petersburg"),
        ("г. Санкт‑Петербург, Россия", "saint_petersburg"),
        ("САНКТ ПЕТЕРБУРГ", "saint_petersburg"),
        ("спб", "saint_petersburg"),
        ("Saint Petersburg", "saint_petersburg"),
        ("saint_petersburg", "saint_petersburg"),
        ("St. Petersburg", "saint_petersburg"),
        ("stpetersburg", "saint_petersburg"),
        ("", None),
        (None, None),
    ],
)
def test_market_city_labels(label, region):
    assert _pricing_region(label) == region


@pytest.mark.parametrize(
    "city",
    [
        "Ачинск, Красноярский край",
        "Красноярский край",
        "Красноярская улица, Москва",
        "не Красноярск",
        "Красноярск / Москва",
        "Москва, Красноярск",
        "Красноярск-2",
        "Норильск, Krasnoyarsk Krai",
        "не Санкт-Петербург",
        "Санкт-Петербург / Москва",
        "Санкт-Петербургская улица",
        "Красноярск, Санкт-Петербург",
        "St. Petersburg, Florida",
        "кроме СПб",
    ],
)
def test_unconfirmed_market_cannot_change_the_regional_price(city):
    locations = ["Красноярск", "г. Красноярск", city, "Санкт-Петербург", "СПб", "Saint Petersburg"]
    prices = [5000, 6000, 7000, 10000, 12000, 14000]
    quotes = [
        {
            "source": f"synthetic-{index}",
            "city": location,
            "operation_name": "замена свечей",
            "price_rub": prices[index],
            "includes_parts": False,
            "labor_only": True,
            "confidence": "medium",
        }
        for index, location in enumerate(locations)
    ]
    result = estimate_repair_work_cost(
        vehicle="SYNTHETIC sedan",
        city="Красноярск",
        work_items=["замена свечей"],
        quotes_json=quotes,
        auto_research=False,
        use_internal_experience=False,
    )
    op = result["operation_estimates"][0]
    assert op["sample"]["regional_counts"] == {"krasnoyarsk": 2, "saint_petersburg": 3}
    assert op["pricing_method"] == "saint_petersburg_market_mean"
    assert op["autostop_price_rub"] == 13800


@pytest.mark.parametrize(
    ("phrase", "city"),
    [
        ("Прайс в Красноярске", "Красноярск"),
        ("Мастерские г. Красноярска", "Красноярск"),
        ("Красноярск, Красноярский край", "Красноярск"),
        ("Автосервис в Санкт-Петербурге", "Санкт-Петербург"),
        ("Сервисы Санкт‑Петербурга", "Санкт-Петербург"),
        ("Цены в г. СПб", "Санкт-Петербург"),
        ("Запчасти не включены, г. Красноярск", "Красноярск"),
        ("Не Красноярск, а Санкт-Петербург", "Санкт-Петербург"),
        ("Не в г. Красноярске", ""),
        ("Не для Красноярска", ""),
        ("Кроме СПб", ""),
        ("За пределами Красноярска", ""),
        ("Вне Санкт-Петербурга", ""),
        ("Ачинск, Красноярский край", ""),
        ("Сервисы Красноярского края", ""),
        ("Москва, ул. Красноярская", ""),
        ("Санкт-Петербургская улица", ""),
        ("Станция Красноярск-Северный", ""),
        ("Красноярск-2", ""),
        ("Красноярск / Москва", ""),
        ("Москва/СПб", ""),
        ("Красноярск и Санкт-Петербург", ""),
        ("Цены в Красноярском крае", ""),
        ("Автосервис под Красноярском", ""),
        ("Красноярск и Новосибирск", ""),
        ("Москва или Санкт-Петербург", ""),
        ("Не обслуживаем в Красноярске", ""),
        ("Все города, кроме Красноярска и СПб", ""),
        ("Рядом с Красноярском", ""),
        ("Вблизи Санкт-Петербурга", ""),
        ("Прайс по Красноярску", "Красноярск"),
        ("Цены для Санкт-Петербурга", "Санкт-Петербург"),
        ("В Красноярске и в Санкт-Петербурге", ""),
        ("Сеть в Красноярске и области", ""),
        ("Прайс в Санкт-Петербурге и Ленинградской области", ""),
        ("Сервисы Красноярска и края", ""),
        ("Автосервис в Красноярске и цены на ремонт", "Красноярск"),
        ("Красноярск, запчасти не включены", "Красноярск"),
        ("Не включает запчасти. Работа в Красноярске", "Красноярск"),
        ("Услуги в СПб, кроме шиномонтажа", "Санкт-Петербург"),
    ],
)
def test_price_snippet_requires_one_observed_city(phrase, city):
    rows, _ = parse_public_work_evidence(
        {
            "source": "synthetic",
            "url": "https://source.example/",
            "snippet": f"{phrase}. Замена масла, только работа 5000 руб.",
        },
        "цена Красноярск",
        [{"normalized_name": "замена масла"}],
        "labor_prices",
    )
    assert len(rows) == 1
    assert rows[0]["city"] == city
