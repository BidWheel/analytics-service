from sqlalchemy import func, inspect, or_, select, text
from sqlalchemy.dialects import postgresql

from app.models import Event, EventStatus


def _claim_query():
    """The worker's claim query (see ``process_pending_events``)."""
    return (
        select(Event)
        .where(
            Event.status == EventStatus.pending,
            or_(Event.next_retry_at.is_(None), Event.next_retry_at <= func.now()),
        )
        .order_by(Event.received_at, Event.id)
        .limit(100)
        .with_for_update(skip_locked=True)
    )


def test_pending_queue_index_exists_and_is_partial(db_session):
    indexes = {i["name"]: i for i in inspect(db_session.get_bind()).get_indexes("events")}

    index = indexes["ix_events_pending_queue"]
    assert index["column_names"] == ["received_at", "id"]
    assert "pending" in index["dialect_options"]["postgresql_where"]


def test_worker_claim_query_uses_the_pending_queue_index(db_session):
    sql = str(_claim_query().compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    ))
    # Make the planner choose by index availability, not by the tiny test table's statistics.
    db_session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = "\n".join(
        row[0] for row in db_session.execute(text(f"EXPLAIN {sql}"))
    )
    db_session.rollback()

    assert "ix_events_pending_queue" in plan, plan
