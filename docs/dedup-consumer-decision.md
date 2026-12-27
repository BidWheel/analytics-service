# Deduplication of events without `event_id`: decision for consumers

Status: **decided (2026-12-27): phased path, option A now, option C later** (owner: service team +
Data Analyst). The service keeps the current behaviour (`DEDUP_BY_CONTENT=true`) until every
consumer sends `event_id`; see the decision log at the end. Consumer answers are still being
collected.

## Current behaviour
- `POST /events` with `event_id`: idempotent by that id. Repeat gives `200` and the header
  `X-Deduplicated: event_id`; same id with different content gives `409`.
- `POST /events` without `event_id`: the id is derived from `event_type`, `source`, `user_id`,
  `session_id`, `payload` and the instant `occurred_at` (UTC). A repeat of identical content gives
  `200` and the header `X-Deduplicated: content`, and **nothing new is stored or counted**.
- An event sent with `event_id` and the same event sent without it are **not** merged.
- After retention purges an event, its id is free again and a late retry is stored as new.

## Why it needs a decision
Two genuinely different events with identical content and the same `occurred_at` (down to the
microsecond) are merged into one, so reports can undercount. Risk is higher for clients that send
low-precision timestamps (whole seconds) and empty payloads, e.g. clicks.

## Options
| # | Option | Effect on consumers |
|---|---|---|
| A | Keep as is (`DEDUP_BY_CONTENT=true`) | None. Merging stays possible; visible via `X-Deduplicated: content`. |
| B | Disable content merge (`DEDUP_BY_CONTENT=false`) | Events without `event_id` are never merged; blind retries create duplicates and inflate reports. Clients must send `event_id` to be safe. |
| C | Make `event_id` mandatory (`422` without it) | Breaking change; honest idempotency. Needs all clients updated first. |

Recommended path (phased, nothing breaks at any step):
1. Tell consumers about `X-Deduplicated` and ask them to log it and start sending `event_id`.
2. Collect answers to the questions below.
3. When every consumer sends `event_id`, make it mandatory (option C) in a separate release.

## Questions for each consumer
1. Can you send a client-generated `event_id` (UUID) with every event? From when?
2. Can two legitimate events of yours share type, source, user, session, payload **and** timestamp?
3. What precision does your `occurred_at` have (microseconds, milliseconds, seconds)?
4. How long can your client keep retrying one event? (must stay below `EVENT_RETENTION_DAYS`)
5. Do you depend on a repeat returning `200` rather than `201`?

## Decision log
| date | consumer | answers / decision |
|---|---|---|
| 2026-12-27 | service team | **Decision:** follow the recommended phased path. <br>1. **Now (option A):** keep `DEDUP_BY_CONTENT=true`; no code change, nothing breaks. Announce the `X-Deduplicated` header to consumers and ask them to log it and start sending `event_id`. <br>2. **Collect** each consumer's answers to the questions above (add one row per consumer below). <br>3. **Later (option C):** when every consumer sends `event_id`, make it mandatory (`422` without it) in a separate release. Option B (`DEDUP_BY_CONTENT=false`) is rejected: it inflates reports on blind retries. |
| | _consumer_ | _answers: event_id from when / identical events possible / `occurred_at` precision / retry window / relies on 200 vs 201_ |
