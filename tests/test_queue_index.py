from sqlalchemy import inspect, text
from sqlalchemy.dialects import postgresql

from app.services.event_processing import _pick_next_query


def _claim_query():
    """The queue-head query of the worker's atomic claim (see ``_claim_next``)."""
    return _pick_next_query()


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
