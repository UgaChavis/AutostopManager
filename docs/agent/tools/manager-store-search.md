# manager.store_search — Поиск сущностей Store

Основной модуль: [E9](../modules/E9.md); другие модули: нет.
Классификация: active. Состояние реализации: implemented.
Источник: store; первичная база: AutoStop Store authoritative offer context. Исполнение: network_read.

Вызов: native Manager MCP `store_search`.

Входы: `entity`, `query`, `filters`, `cursor`, `limit`.
Defaults: `{"cursor":null,"filters":null,"limit":25,"query":""}`.
Обязательные facade поля: `entity`.
Текущая inputSchema и проверка версии — [D1](../modules/D1.md).

Синтетический вход (форма, не утверждение о реальном автомобиле/артикуле):
```json
{"entity":"store_sourcing_offer","filters":{"armtek_brand":"DEMO","required_qty":2},"limit":8,"query":"DEMO-123"}
```
Вход, отклоняемый схемой до исполнения инструмента:
```json
{"entity":null}
```

Выход: Store envelope format=store_agent_v1: ok/status/summary/items/changes/page/warnings/meta/generated_at.; page gives has_more/next_cursor/replay_cursor/limit; meta preserves source snapshot/principal context. Errors use summary.error_code/message/details..
Ошибки и неполнота: Unsupported entity or malformed query/filter/cursor/limit returns Store blocked/error envelope; transport/auth and source errors retain summary.error_code and sanitized meta.http_status..

- Private Store read; do not send returned business data to public web or persist it in the general source registry.
- entity is one of store_part/store_order/store_quote_request/store_batch/store_warehouse_operation/store_marketplace_listing/store_state/store_sourcing_offer.
- Use the live Store response for offer/stock/order claims; this operation makes no reservation, order or payment.
- При подборе ROSSKO и BERG передавай filters.required_qty и сверяй available_qty, availability и lead_time_days. 0 означает получение сегодня по подтверждённым условиям источника, null — неизвестный числовой срок.
- Для точного поиска ARMTEK используй store_sourcing_offer, артикул в query, бренд в filters.armtek_brand и требуемое количество в filters.required_qty.
- ARMTEK проверяет одну единицу при опущенном required_qty. Используй limit>=4, чтобы оставить ему место в общей выдаче.
- Проверяй summary.armtek_status, warnings и provider=armtek. Для срока используй estimated_delivery_at и guaranteed_delivery_at по [F4](../modules/F4.md), lead_time_days служит для сравнения. Учитывай delivery_probability_percent по [справочнику ARMTEK](../references/armtek.md).

Подробный контракт: [справочник](../references/store-api.md).
