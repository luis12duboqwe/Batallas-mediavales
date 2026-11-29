from datetime import timedelta
import threading

import pytest

from app import models
from app.services import balance, production, queue, troops
from test_building_sqlite_transactions import (
    NOW, _hold_first_reservation, _run_pair, transactions,
)


@pytest.fixture(autouse=True)
def training_clock(monkeypatch):
    monkeypatch.setattr(troops, "utc_now", lambda: NOW)
    monkeypatch.setattr(queue, "utc_now", lambda: NOW)
    monkeypatch.setattr(troops, "_run_training_side_effects", lambda *_: None)


def test_training_payment_and_read_preserve_single_tick(transactions, db_session, monkeypatch):
    Session, city_id, _, engine = transactions
    db_session.add(models.Building(city_id=city_id, name="barracks", level=1))
    db_session.commit()
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE cities")

    def payment():
        with Session() as db:
            return troops.queue_training(db, db.get(models.City, city_id), "basic_infantry", 1).paid_cost

    def read():
        with Session() as db:
            return production.recalculate_resources(db, db.get(models.City, city_id)).wood

    cost, _ = _run_pair(payment, read, events, engine)
    db_session.expire_all()
    city = db_session.get(models.City, city_id)
    for resource, rate in balance.PRODUCTION_RATES_PER_HOUR.items():
        assert getattr(city, resource) == pytest.approx(1000 + rate - cost.get(resource, 0))


def test_two_training_payments_charge_once(transactions, db_session, monkeypatch):
    Session, city_id, _, engine = transactions
    city = db_session.get(models.City, city_id)
    city.wood = 50
    db_session.query(models.PremiumStatus).one().second_troop_queue = True
    db_session.add(models.Building(city_id=city_id, name="barracks", level=1))
    db_session.commit()
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def payment():
        with Session() as db:
            try:
                return troops.queue_training(db, db.get(models.City, city_id), "basic_infantry", 1).paid_cost
            except ValueError as error:
                return str(error)

    cost, rejected = _run_pair(payment, payment, events, engine)
    assert rejected == "Insufficient resources"
    db_session.expire_all()
    assert db_session.query(models.TroopQueue).filter_by(city_id=city_id).count() == 1
    city = db_session.get(models.City, city_id)
    for resource, rate in balance.PRODUCTION_RATES_PER_HOUR.items():
        initial = 50 if resource == "wood" else 1000
        assert getattr(city, resource) == pytest.approx(initial + rate - cost.get(resource, 0))


@pytest.mark.parametrize("competitor,completion_first", [
    ("cancel", False), ("complete", False), ("complete", True),
])
def test_troop_cancel_completion_and_refund_once(
    transactions, db_session, monkeypatch, competitor, completion_first
):
    Session, city_id, owner_id, engine = transactions
    row = models.TroopQueue(
        city_id=city_id, troop_type="basic_infantry", amount=2,
        finish_time=NOW + timedelta(seconds=1), paid_cost={"wood": 100},
    )
    db_session.add(row)
    db_session.commit()
    queue_id = row.id
    monkeypatch.setattr(
        troops, "utc_now",
        lambda: NOW + timedelta(seconds=2)
        if competitor == "complete" and threading.current_thread().name == (
            "first" if completion_first else "second"
        ) else NOW,
    )
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def cancel():
        with Session() as db:
            return troops.cancel_troop_queue(db, queue_id, owner_id)

    def complete():
        with Session() as db:
            return troops.process_troop_queues(db)

    second_op = complete if competitor == "complete" else cancel
    first, second = _run_pair(
        complete if completion_first else cancel,
        cancel if completion_first else second_op,
        events, engine,
    )
    db_session.expire_all()
    assert db_session.get(models.TroopQueue, queue_id) is None
    trained = db_session.query(models.Troop).filter_by(city_id=city_id, unit_type="basic_infantry").one_or_none()
    if completion_first:
        assert len(first) == 1 and second is False and trained.quantity == 2
        assert db_session.get(models.City, city_id).wood == pytest.approx(1000)
    else:
        assert first is True and second == ([] if competitor == "complete" else False)
        assert trained is None
        assert db_session.get(models.City, city_id).wood == pytest.approx(1095)


def test_worker_settles_and_completes_same_locked_queue(transactions, db_session, monkeypatch):
    Session, city_id, owner_id, engine = transactions
    row = models.TroopQueue(
        city_id=city_id, troop_type="basic_infantry", amount=2,
        finish_time=NOW + timedelta(seconds=1), paid_cost={"wood": 100},
    )
    db_session.add(row)
    db_session.commit()
    queue_id = row.id
    monkeypatch.setattr(queue, "utc_now", lambda: NOW + timedelta(seconds=2))
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def worker():
        with Session() as db:
            settlements, ids = queue._settle_due_training_economy(db, now=NOW + timedelta(seconds=2))
            result = troops.process_troop_queues(db, now=NOW + timedelta(seconds=2), queue_ids=ids)
            return settlements, result

    def cancel():
        with Session() as db:
            return troops.cancel_troop_queue(db, queue_id, owner_id)

    (settlements, finished), cancelled = _run_pair(worker, cancel, events, engine)
    assert len(settlements) == len(finished) == 1
    assert cancelled is False
    db_session.expire_all()
    assert db_session.get(models.City, city_id).wood == pytest.approx(1015)
    assert db_session.query(models.Troop).filter_by(city_id=city_id).one().quantity == 2


def test_worker_defers_queue_not_selected_for_settlement(transactions):
    Session, city_id, _, _ = transactions
    with Session() as worker, Session() as other:
        settlements, ids = queue._settle_due_training_economy(worker, now=NOW)
        assert settlements == [] and ids == []
        other.add(models.TroopQueue(
            city_id=city_id, troop_type="basic_infantry", amount=2,
            finish_time=NOW - timedelta(seconds=1), paid_cost={"wood": 100},
        ))
        other.commit()
        assert troops.process_troop_queues(worker, now=NOW, queue_ids=ids) == []
    with Session() as check:
        assert check.query(models.TroopQueue).filter_by(city_id=city_id).count() == 1
        assert check.query(models.Troop).filter_by(city_id=city_id).count() == 0


def test_completion_refreshes_stale_troop_count(transactions, db_session):
    Session, city_id, _, _ = transactions
    db_session.add_all([
        models.Troop(city_id=city_id, unit_type="basic_infantry", quantity=10),
        models.TroopQueue(
            city_id=city_id, troop_type="basic_infantry", amount=3,
            finish_time=NOW - timedelta(seconds=1), paid_cost={"wood": 100},
        ),
    ])
    db_session.commit()
    with Session() as stale, Session() as other:
        troop = stale.query(models.Troop).filter_by(city_id=city_id).one()
        other.query(models.Troop).filter_by(city_id=city_id).one().quantity = 20
        other.commit()
        assert len(troops.process_troop_queues(stale)) == 1
        assert troop.quantity == 23


@pytest.mark.parametrize("initial", [None, 10])
def test_two_due_batches_same_troop_preserve_both_increments(transactions, db_session, initial):
    Session, city_id, _, _ = transactions
    if initial is not None:
        db_session.add(models.Troop(city_id=city_id, unit_type="basic_infantry", quantity=initial))
    db_session.query(models.PremiumStatus).one().second_troop_queue = True
    rows = [models.TroopQueue(city_id=city_id, troop_type="basic_infantry", amount=amount,
                            finish_time=NOW + timedelta(seconds=offset), paid_cost={"wood": 100})
            for amount, offset in ((2, -2), (3, -1), (7, 60))]
    db_session.add_all(rows)
    db_session.commit()
    due = [row.id for row in rows[:2]]
    future = rows[2].id
    with Session() as worker:
        assert worker.autoflush is False
        if initial is not None:
            # Exercise the identity map refresh path with an already loaded row.
            worker.query(models.Troop).filter_by(city_id=city_id).one()
        completed = troops.process_troop_queues(worker, now=NOW)
        assert [row["amount"] for row in completed] == [2, 3]
        assert troops.process_troop_queues(worker, now=NOW) == []
    with Session() as check:
        assert check.query(models.Troop).filter_by(city_id=city_id, unit_type="basic_infantry").one().quantity == (initial or 0) + 5
        assert all(check.get(models.TroopQueue, qid) is None for qid in due)
        assert check.get(models.TroopQueue, future).amount == 7
