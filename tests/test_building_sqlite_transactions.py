import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app import models
from app.services import balance, building, production


NOW = datetime(2026, 8, 18, 19, 0, tzinfo=timezone.utc)


@pytest.fixture
def transactions(db_session, city, monkeypatch):
    engine = db_session.get_bind()
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite WAL writer reservation")
    db_session.commit()
    with engine.connect() as connection:
        original_journal = connection.exec_driver_sql("PRAGMA journal_mode").scalar()
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    city_id, owner_id = city.id, city.owner_id
    for resource in balance.RESOURCE_FIELDS:
        setattr(city, resource, 1000.0)
    city.last_production = NOW - timedelta(hours=1)
    db_session.add(models.PremiumStatus(user_id=owner_id))
    db_session.commit()
    monkeypatch.setattr(building, "utc_now", lambda: NOW)
    monkeypatch.setattr(production, "utc_now", lambda: NOW)
    monkeypatch.setattr(building, "_run_completion_side_effects", lambda *_: None)
    try:
        yield sessionmaker(bind=engine, autoflush=False), city_id, owner_id, engine
    finally:
        db_session.rollback()
        if original_journal != "wal":
            engine.dispose()
            with engine.connect() as connection:
                connection.exec_driver_sql(f"PRAGMA journal_mode={original_journal}")


def _hold_first_reservation(monkeypatch, engine, second_statement):
    held = threading.Event()
    attempted = threading.Event()
    release = threading.Event()
    original = building._reserve_sqlite_writer

    def reserve(db):
        owned = original(db)
        if threading.current_thread().name == "first":
            held.set()
            assert release.wait(15)
        return owned

    def observe(_conn, _cursor, statement, _params, _context, _many):
        if threading.current_thread().name == "second" and second_statement in statement:
            attempted.set()

    monkeypatch.setattr(building, "_reserve_sqlite_writer", reserve)
    event.listen(engine, "before_cursor_execute", observe)
    return held, attempted, release, observe


def _run_pair(first, second, events, engine):
    held, attempted, release, observe = events

    def named(name, work):
        threading.current_thread().name = name
        return work()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(named, "first", first)
            assert held.wait(15)
            second_future = pool.submit(named, "second", second)
            try:
                assert attempted.wait(15)
            finally:
                release.set()
            return first_future.result(timeout=30), second_future.result(timeout=30)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", observe)


def test_build_payment_and_read_preserve_single_tick(transactions, db_session, monkeypatch):
    Session, city_id, _, engine = transactions
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE cities")

    def payment():
        with Session() as db:
            return building.queue_upgrade(db, db.get(models.City, city_id), "town_hall").paid_cost

    def read():
        with Session() as db:
            return production.recalculate_resources(db, db.get(models.City, city_id)).wood

    cost, _ = _run_pair(payment, read, events, engine)
    db_session.expire_all()
    city = db_session.get(models.City, city_id)
    for resource, rate in balance.PRODUCTION_RATES_PER_HOUR.items():
        assert getattr(city, resource) == pytest.approx(1000 + rate - cost.get(resource, 0))
    assert city.last_production.replace(tzinfo=timezone.utc) == NOW


def test_two_build_payments_charge_once(transactions, db_session, monkeypatch):
    Session, city_id, _, engine = transactions
    status = db_session.query(models.PremiumStatus).one()
    status.second_build_queue = True
    city = db_session.get(models.City, city_id)
    city.wood = 300
    db_session.commit()
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def payment(kind):
        with Session() as db:
            try:
                return building.queue_upgrade(db, db.get(models.City, city_id), kind).paid_cost
            except ValueError as error:
                return str(error)

    first, second = _run_pair(lambda: payment("town_hall"), lambda: payment("warehouse"), events, engine)
    assert isinstance(first, dict)
    assert second == "Insufficient resources"
    db_session.expire_all()
    city = db_session.get(models.City, city_id)
    assert db_session.query(models.BuildingQueue).filter_by(city_id=city_id).count() == 1
    for resource, rate in balance.PRODUCTION_RATES_PER_HOUR.items():
        initial = 300 if resource == "wood" else 1000
        assert getattr(city, resource) == pytest.approx(initial + rate - first.get(resource, 0))


@pytest.mark.parametrize("completion_first", [False, True])
def test_cancel_and_completion_have_one_winner(
    transactions, db_session, monkeypatch, completion_first
):
    Session, city_id, owner_id, engine = transactions
    queue = models.BuildingQueue(
        city_id=city_id, building_type="town_hall", target_level=1,
        finish_time=NOW + timedelta(seconds=1), paid_cost={"wood": 100},
    )
    db_session.add(queue)
    db_session.commit()
    queue_id = queue.id
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")
    monkeypatch.setattr(
        building, "utc_now",
        lambda: NOW + timedelta(seconds=2)
        if threading.current_thread().name == ("first" if completion_first else "second")
        else NOW,
    )

    def cancel():
        with Session() as db:
            return building.cancel_building_queue(db, queue_id, owner_id)

    def complete():
        with Session() as db:
            return building.process_building_queues(db)

    first, second = _run_pair(
        complete if completion_first else cancel,
        cancel if completion_first else complete,
        events, engine,
    )
    db_session.expire_all()
    assert db_session.get(models.BuildingQueue, queue_id) is None
    row = db_session.query(models.Building).filter_by(city_id=city_id, name="town_hall").one_or_none()
    if completion_first:
        assert len(first) == 1 and second is False
        assert row.level == 1
        assert db_session.get(models.City, city_id).wood == pytest.approx(1000)
    else:
        assert first is True and second == []
        assert row is None
        assert db_session.get(models.City, city_id).wood == pytest.approx(1095)


def test_double_cancel_refunds_once(transactions, db_session, monkeypatch):
    Session, city_id, owner_id, engine = transactions
    queue = models.BuildingQueue(
        city_id=city_id, building_type="town_hall", target_level=1,
        finish_time=NOW + timedelta(hours=1), paid_cost={"wood": 100},
    )
    db_session.add(queue)
    db_session.commit()
    queue_id = queue.id
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def cancel():
        with Session() as db:
            return building.cancel_building_queue(db, queue_id, owner_id)

    assert _run_pair(cancel, cancel, events, engine) == (True, False)
    db_session.expire_all()
    assert db_session.get(models.BuildingQueue, queue_id) is None
    assert db_session.get(models.City, city_id).wood == pytest.approx(1095)


def test_losing_cancel_does_not_close_caller_transaction(transactions, db_session, monkeypatch):
    Session, city_id, owner_id, engine = transactions
    queue = models.BuildingQueue(
        city_id=city_id, building_type="town_hall", target_level=1,
        finish_time=NOW + timedelta(hours=1), paid_cost={"wood": 100},
    )
    db_session.add(queue)
    db_session.commit()
    queue_id = queue.id
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def first():
        with Session() as db:
            return building.cancel_building_queue(db, queue_id, owner_id)

    def second():
        with Session() as db, db.begin():
            result = building.cancel_building_queue(db, queue_id, owner_id)
            assert db.execute(text("SELECT 1")).scalar() == 1
            return result

    assert _run_pair(first, second, events, engine) == (True, False)


def test_losing_cancel_preserves_external_connection_transaction(transactions, db_session, monkeypatch):
    Session, city_id, owner_id, engine = transactions
    queue = models.BuildingQueue(
        city_id=city_id, building_type="town_hall", target_level=1,
        finish_time=NOW + timedelta(hours=1), paid_cost={"wood": 100},
    )
    db_session.add(queue)
    db_session.commit()
    queue_id = queue.id
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def first():
        with Session() as db:
            return building.cancel_building_queue(db, queue_id, owner_id)

    def second():
        with engine.connect() as connection, connection.begin():
            with Session(bind=connection) as db:
                result = building.cancel_building_queue(db, queue_id, owner_id)
                assert connection.execute(text("SELECT 1")).scalar() == 1
                return result

    assert _run_pair(first, second, events, engine) == (True, False)


@pytest.mark.parametrize("operation", ["create", "cancel", "complete"])
@pytest.mark.parametrize("begin_after_read", [False, True])
def test_operations_reject_pending_city_changes(transactions, db_session, operation, begin_after_read):
    Session, city_id, owner_id, _ = transactions
    city = db_session.get(models.City, city_id)
    city.last_production = NOW
    queue = models.BuildingQueue(
        city_id=city_id, building_type="town_hall", target_level=1,
        finish_time=NOW - timedelta(seconds=1), paid_cost={"wood": 100},
    )
    db_session.add(queue)
    db_session.commit()
    queue_id = queue.id
    city.wood = 800

    with Session() as other:
        other.get(models.City, city_id).wood = 700
        other.commit()
    if begin_after_read:
        db_session.execute(text("BEGIN"))
    with pytest.raises(RuntimeError, match="Pending building economy changes"):
        if operation == "create":
            building.queue_upgrade(db_session, city, "town_hall")
        elif operation == "cancel":
            building.cancel_building_queue(db_session, queue_id, owner_id)
        else:
            building.process_building_queues(db_session)
    assert city.wood == 800
    db_session.rollback()
    db_session.expire_all()
    assert db_session.get(models.City, city_id).wood == pytest.approx(700)


@pytest.mark.parametrize("operation", ["create", "cancel"])
def test_closed_world_rejection_releases_owned_reservation(
    transactions, db_session, monkeypatch, operation
):
    Session, city_id, owner_id, _ = transactions
    queue = models.BuildingQueue(
        city_id=city_id, building_type="town_hall", target_level=1,
        finish_time=NOW + timedelta(hours=1), paid_cost={"wood": 100},
    )
    db_session.add(queue)
    db_session.commit()
    queue_id = queue.id
    original = building._reserve_sqlite_writer

    def pause_before_reservation(db):
        with Session() as other:
            world = other.query(models.World).one()
            world.lifecycle_status = "paused"
            other.commit()
        return original(db)

    monkeypatch.setattr(building, "_reserve_sqlite_writer", pause_before_reservation)
    with Session() as db:
        with pytest.raises(ValueError, match="World is not open"):
            if operation == "create":
                building.queue_upgrade(db, db.get(models.City, city_id), "town_hall")
            else:
                building.cancel_building_queue(db, queue_id, owner_id)
        with Session() as other:
            other.execute(text("UPDATE cities SET wood = wood WHERE id = :id"), {"id": city_id})
            other.rollback()


def test_creation_revalidates_original_owner_after_premium_commit(transactions, db_session, monkeypatch):
    Session, city_id, _, _ = transactions
    new_owner = models.User(username="new-owner", email="new-owner@example.com", hashed_password="placeholder")
    db_session.add(new_owner)
    db_session.commit()
    new_owner_id = new_owner.id
    original = building.premium_service.get_or_create_status

    def commit_and_transfer(db, user):
        status = original(db, user)
        db.commit()
        with Session() as other:
            other.get(models.City, city_id).owner_id = new_owner_id
            other.commit()
        return status

    monkeypatch.setattr(building.premium_service, "get_or_create_status", commit_and_transfer)
    with Session() as db:
        with pytest.raises(ValueError, match="City not found"):
            building.queue_upgrade(db, db.get(models.City, city_id), "town_hall")
    db_session.expire_all()
    assert db_session.get(models.City, city_id).owner_id == new_owner_id
    assert db_session.query(models.BuildingQueue).count() == 0


@pytest.mark.parametrize("operation", ["missing_cancel", "empty_processing"])
def test_empty_operation_releases_owned_reservation(transactions, operation):
    Session, _, owner_id, engine = transactions
    with Session() as db:
        if operation == "missing_cancel":
            assert building.cancel_building_queue(db, -42, owner_id) is False
        else:
            assert building.process_building_queues(db) == []
        with engine.connect() as other:
            other.exec_driver_sql("PRAGMA busy_timeout=0")
            try:
                other.execute(text("UPDATE cities SET wood = wood"))
            finally:
                other.exec_driver_sql("PRAGMA busy_timeout=5000")


def test_wal_stale_economic_snapshot_fails_without_losing_tick(transactions):
    Session, city_id, _, _ = transactions
    with Session() as writer, Session() as reader:
        writer.execute(text("BEGIN"))
        stale = writer.get(models.City, city_id)
        production.recalculate_resources(reader, reader.get(models.City, city_id))
        with pytest.raises(OperationalError) as error:
            building.queue_upgrade(writer, stale, "town_hall")
        assert error.value.orig.sqlite_errorname == "SQLITE_BUSY_SNAPSHOT"
        writer.rollback()
    with Session() as check:
        assert check.get(models.City, city_id).wood == pytest.approx(1015)
        assert check.query(models.BuildingQueue).count() == 0


def test_pending_premium_change_is_not_discarded(transactions, db_session):
    _, city_id, _, _ = transactions
    status = db_session.query(models.PremiumStatus).one()
    status.second_build_queue = True
    db_session.add(models.BuildingQueue(
        city_id=city_id, building_type="warehouse", target_level=1,
        finish_time=NOW + timedelta(hours=1), paid_cost={"wood": 100},
    ))
    db_session.flush()
    building.queue_upgrade(db_session, db_session.get(models.City, city_id), "town_hall")
    db_session.refresh(status)
    assert status.second_build_queue is True
    assert db_session.query(models.BuildingQueue).filter_by(city_id=city_id).count() == 2


@pytest.mark.parametrize("operation", ["missing_cancel", "empty_processing"])
def test_empty_operation_preserves_caller_transaction_and_stale_snapshot(transactions, operation):
    Session, city_id, owner_id, _ = transactions
    with Session() as db, Session() as other, db.begin():
        db.execute(text("BEGIN"))
        db.get(models.City, city_id)
        other.execute(text("UPDATE cities SET wood = wood + 1 WHERE id = :id"), {"id": city_id})
        other.commit()
        if operation == "missing_cancel":
            assert building.cancel_building_queue(db, -42, owner_id) is False
        else:
            assert building.process_building_queues(db) == []
        assert db.get(models.City, city_id).wood == pytest.approx(1000)
