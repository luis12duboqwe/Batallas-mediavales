from datetime import timedelta
import threading

import pytest

from app import models
from app.services import balance, production, research
from test_building_sqlite_transactions import (
    NOW, _hold_first_reservation, _run_pair, transactions,
)


@pytest.fixture(autouse=True)
def research_clock(monkeypatch):
    monkeypatch.setattr(research, "utc_now", lambda: NOW)


def test_research_payment_and_read_preserve_single_tick(transactions, db_session, monkeypatch):
    Session, city_id, _, engine = transactions
    db_session.add_all([
        models.Building(city_id=city_id, name="academy", level=1),
        models.Building(city_id=city_id, name="barracks", level=3),
    ])
    db_session.commit()
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE cities")

    def payment():
        with Session() as db:
            return research.queue_research(db, db.get(models.City, city_id), "heavy_infantry").paid_cost

    def read():
        with Session() as db:
            return production.recalculate_resources(db, db.get(models.City, city_id)).wood

    cost, _ = _run_pair(payment, read, events, engine)
    db_session.expire_all()
    city = db_session.get(models.City, city_id)
    for resource, rate in balance.PRODUCTION_RATES_PER_HOUR.items():
        assert getattr(city, resource) == pytest.approx(1000 + rate - cost.get(resource, 0))


def test_two_research_payments_charge_once(transactions, db_session, monkeypatch):
    Session, city_id, _, engine = transactions
    db_session.add_all([
        models.Building(city_id=city_id, name="academy", level=1),
        models.Building(city_id=city_id, name="barracks", level=3),
    ])
    db_session.commit()
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def payment():
        with Session() as db:
            try:
                return research.queue_research(db, db.get(models.City, city_id), "heavy_infantry").paid_cost
            except ValueError as error:
                return str(error)

    cost, rejected = _run_pair(payment, payment, events, engine)
    assert rejected == "Technology research already queued"
    db_session.expire_all()
    assert db_session.query(models.ResearchQueue).filter_by(city_id=city_id).count() == 1
    city = db_session.get(models.City, city_id)
    for resource, rate in balance.PRODUCTION_RATES_PER_HOUR.items():
        assert getattr(city, resource) == pytest.approx(1000 + rate - cost.get(resource, 0))


@pytest.mark.parametrize("competitor,completion_first", [
    ("cancel", False), ("complete", False), ("complete", True),
])
def test_research_cancel_completion_and_refund_once(
    transactions, db_session, monkeypatch, competitor, completion_first
):
    Session, city_id, owner_id, engine = transactions
    row = models.ResearchQueue(
        city_id=city_id, tech_name="heavy_infantry",
        finish_time=NOW + timedelta(seconds=1), paid_cost={"wood": 100},
    )
    db_session.add(row)
    db_session.commit()
    queue_id = row.id
    monkeypatch.setattr(
        research, "utc_now",
        lambda: NOW + timedelta(seconds=2)
        if competitor == "complete" and threading.current_thread().name == (
            "first" if completion_first else "second"
        ) else NOW,
    )
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def cancel():
        with Session() as db:
            return research.cancel_research_queue(db, queue_id, owner_id)

    def complete():
        with Session() as db:
            return research.process_research_queues(db)

    second_op = complete if competitor == "complete" else cancel
    first, second = _run_pair(
        complete if completion_first else cancel,
        cancel if completion_first else second_op,
        events, engine,
    )
    db_session.expire_all()
    assert db_session.get(models.ResearchQueue, queue_id) is None
    unlocked = db_session.query(models.Research).filter_by(city_id=city_id).count()
    if completion_first:
        assert len(first) == 1 and second is False and unlocked == 1
        assert db_session.get(models.City, city_id).wood == pytest.approx(1000)
    else:
        assert first is True and second == ([] if competitor == "complete" else False)
        assert unlocked == 0
        assert db_session.get(models.City, city_id).wood == pytest.approx(1095)


def test_completion_refreshes_stale_city_research_mirror(transactions, db_session):
    Session, city_id, _, _ = transactions
    db_session.add(models.ResearchQueue(
        city_id=city_id, tech_name="heavy_infantry",
        finish_time=NOW - timedelta(seconds=1), paid_cost={"wood": 100},
    ))
    db_session.commit()
    with Session() as stale, Session() as other:
        city = stale.get(models.City, city_id)
        other.get(models.City, city_id).researched_units = ["basic_infantry", "archer"]
        other.commit()
        assert len(research.process_research_queues(stale)) == 1
        assert set(city.researched_units) == {"basic_infantry", "archer", "heavy_infantry"}
