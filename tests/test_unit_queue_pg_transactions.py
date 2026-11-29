import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from app import models
from app.database import SessionLocal, engine
from app.services import production, research, troops


pytestmark = pytest.mark.skipif(
    engine.dialect.name != "postgresql", reason="PostgreSQL row-lock regression"
)
NOW = datetime(2026, 8, 18, 19, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("kind", ["research", "troop"])
@pytest.mark.parametrize("first_operation,second_operation", [
    ("cancel", "cancel"), ("cancel", "complete"), ("complete", "cancel"),
])
def test_locked_queue_single_transition_and_refund(
    db_session, city, monkeypatch, kind, first_operation, second_operation
):
    service = research if kind == "research" else troops
    model = models.ResearchQueue if kind == "research" else models.TroopQueue
    row_args = (
        {"tech_name": "heavy_infantry"} if kind == "research"
        else {"troop_type": "basic_infantry", "amount": 2}
    )
    city.wood = 1000
    city.last_production = NOW
    row = model(
        city_id=city.id, finish_time=NOW + timedelta(seconds=1),
        paid_cost={"wood": 100}, **row_args,
    )
    db_session.add(row)
    db_session.commit()
    queue_id, city_id, owner_id = row.id, city.id, city.owner_id
    monkeypatch.setattr(production, "utc_now", lambda: NOW)
    monkeypatch.setattr(troops, "_run_training_side_effects", lambda *_: None)
    monkeypatch.setattr(
        service, "utc_now",
        lambda: NOW + timedelta(seconds=2)
        if threading.current_thread().name == (
            "first" if first_operation == "complete" else "second"
        ) and "complete" in (first_operation, second_operation) else NOW,
    )
    held, attempted, release = threading.Event(), threading.Event(), threading.Event()
    table = model.__tablename__

    def before(_conn, _cursor, statement, _params, _context, _many):
        if threading.current_thread().name == "second" and table in statement and "FOR UPDATE" in statement:
            attempted.set()

    def after(_conn, _cursor, statement, _params, _context, _many):
        if threading.current_thread().name == "first" and table in statement and "FOR UPDATE" in statement:
            held.set()
            assert release.wait(15)

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)

    def run(name, operation):
        threading.current_thread().name = name
        with SessionLocal() as db:
            if operation == "cancel":
                return (research.cancel_research_queue if kind == "research" else troops.cancel_troop_queue)(
                    db, queue_id, owner_id
                )
            return (research.process_research_queues if kind == "research" else troops.process_troop_queues)(db)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run, "first", first_operation)
            assert held.wait(15)
            second = pool.submit(run, "second", second_operation)
            try:
                assert attempted.wait(15)
            finally:
                release.set()
            first_result, second_result = first.result(timeout=30), second.result(timeout=30)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)

    assert first_result is True if first_operation == "cancel" else len(first_result) == 1
    assert second_result is False if second_operation == "cancel" else second_result == []
    db_session.expire_all()
    assert db_session.get(model, queue_id) is None
    assert db_session.get(models.City, city_id).wood == pytest.approx(
        1080 if first_operation == "cancel" else 1000
    )
    if kind == "research":
        assert db_session.query(models.Research).filter_by(city_id=city_id).count() == (
            1 if first_operation == "complete" else 0
        )
    else:
        trained = db_session.query(models.Troop).filter_by(city_id=city_id).one_or_none()
        assert (trained.quantity if trained else 0) == (2 if first_operation == "complete" else 0)
