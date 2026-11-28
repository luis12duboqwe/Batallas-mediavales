import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import sessionmaker

from app import models
from app.database import Base, get_db
from app.main import app
from app.routers.auth import create_access_token
from app.services import balance, production


NOW = datetime(2026, 8, 18, 18, 0, tzinfo=timezone.utc)


def test_concurrent_city_reads_accrue_one_tick(db_session, city, user, monkeypatch):
    city_id, world_id = city.id, city.world_id
    username, auth_version = user.username, user.auth_version
    for resource in balance.RESOURCE_FIELDS:
        setattr(city, resource, 1000.0)
    city.loyalty = 50.0
    city.last_production = NOW - timedelta(hours=1)
    db_session.commit()
    monkeypatch.setattr(production, "utc_now", lambda: NOW)

    Session = sessionmaker(bind=db_session.get_bind(), autoflush=False)

    def override_db():
        with Session() as db:
            yield db

    barrier = threading.Barrier(8)
    original = production.recalculate_resources

    def simultaneous_recalculation(*args, **kwargs):
        barrier.wait(timeout=15)
        return original(*args, **kwargs)

    monkeypatch.setattr(production, "recalculate_resources", simultaneous_recalculation)
    app.dependency_overrides[get_db] = override_db
    token = create_access_token({"sub": username, "type": "access", "ver": auth_version})
    paths = ["/city/", f"/city/{city_id}", f"/city/{city_id}/status", "/city/"] * 2
    try:
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(
                lambda path: client.get(
                    path, params={"world_id": world_id},
                    headers={"Authorization": "Bearer " + token},
                ),
                paths,
            ))
        assert [response.status_code for response in responses] == [200] * len(paths)
        db_session.expire_all()
        stored = db_session.get(models.City, city_id)
        for resource, rate in balance.PRODUCTION_RATES_PER_HOUR.items():
            assert getattr(stored, resource) == pytest.approx(1000.0 + rate)
        assert stored.loyalty == pytest.approx(52.0)
        assert stored.last_production.replace(tzinfo=timezone.utc) == NOW
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_sqlite_wal_stale_snapshot_retries_without_losing_payment(
    db_session, city, tmp_path, monkeypatch
):
    if db_session.get_bind().dialect.name != "sqlite":
        pytest.skip("SQLite WAL snapshot behavior")

    engine = create_engine(f"sqlite:///{tmp_path / 'snapshot.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(production, "utc_now", lambda: NOW)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        with Session() as setup:
            world = models.World(name="Snapshot", speed_modifier=1, resource_modifier=1)
            setup.add(world)
            setup.flush()
            settlement = models.City(
                name="Snapshot", world_id=world.id, x=0, y=0,
                wood=1000, stone=1000, iron=1000, gold=1000,
                loyalty=50, last_production=NOW - timedelta(hours=1),
            )
            setup.add(settlement)
            setup.commit()
            city_id = settlement.id
        with Session() as reader, Session() as writer:
            reader.execute(text("BEGIN"))
            stale = reader.get(models.City, city_id)
            assert stale.wood == 1000
            writer.execute(
                text("UPDATE cities SET wood = wood - 100 WHERE id = :id"), {"id": city_id}
            )
            writer.commit()
            refreshed = production.recalculate_resources(reader, stale)
            assert refreshed.wood == pytest.approx(900 + balance.PRODUCTION_RATES_PER_HOUR["wood"])
            assert refreshed.stone == pytest.approx(1000 + balance.PRODUCTION_RATES_PER_HOUR["stone"])
            assert refreshed.loyalty == pytest.approx(52)
    finally:
        engine.dispose()


def test_sqlite_tick_reserves_writer_before_reading_balances(db_session, city, monkeypatch):
    engine = db_session.get_bind()
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite writer reservation")
    city_id = city.id
    for resource in balance.RESOURCE_FIELDS:
        setattr(city, resource, 1000.0)
    city.last_production = NOW - timedelta(hours=1)
    db_session.commit()
    monkeypatch.setattr(production, "utc_now", lambda: NOW)
    original = production._calculate_recalculation
    observed = []

    def try_payment(db, locked_city, now):
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA busy_timeout=0")
            try:
                connection.exec_driver_sql(
                    "UPDATE cities SET wood = wood - 100 WHERE id = ?", (city_id,)
                )
                connection.commit()
                observed.append("payment succeeded")
            except OperationalError as error:
                assert isinstance(error.orig, sqlite3.OperationalError)
                assert error.orig.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
                observed.append("writer reserved")
            finally:
                connection.exec_driver_sql("PRAGMA busy_timeout=5000")
        return original(db, locked_city, now)

    monkeypatch.setattr(production, "_calculate_recalculation", try_payment)
    updated = production.recalculate_resources(db_session, city)
    assert observed == ["writer reserved"]
    assert updated.wood == pytest.approx(1000 + balance.PRODUCTION_RATES_PER_HOUR["wood"])


def test_read_waits_for_inflight_payment(db_session, city, monkeypatch):
    city_id = city.id
    for resource in balance.RESOURCE_FIELDS:
        setattr(city, resource, 1000.0)
    city.last_production = NOW - timedelta(hours=1)
    db_session.commit()
    monkeypatch.setattr(production, "utc_now", lambda: NOW)
    Session = sessionmaker(bind=db_session.get_bind(), autoflush=False)
    writer_ready = threading.Event()
    reader_loaded = threading.Event()

    def writer():
        with Session() as db:
            locked, _ = production.lock_and_recalculate_resources(db, city_id)
            production.pay_cost(locked, {"wood": 100.0})
            db.flush()
            writer_ready.set()
            assert reader_loaded.wait(15)
            db.commit()

    def reader():
        assert writer_ready.wait(15)
        with Session() as db:
            stale = db.get(models.City, city_id)
            reader_loaded.set()
            updated, gains = production.recalculate_resources(db, stale, return_gains=True)
            return updated.wood, gains

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer_future = pool.submit(writer)
        reader_future = pool.submit(reader)
        writer_future.result(timeout=30)
        wood, gains = reader_future.result(timeout=30)
    assert wood == pytest.approx(900 + balance.PRODUCTION_RATES_PER_HOUR["wood"])
    assert gains == pytest.approx({resource: 0.0 for resource in balance.RESOURCE_FIELDS})
    db_session.expire_all()
    assert db_session.get(models.City, city_id).wood == pytest.approx(wood)


def test_sqlite_busy_exhaustion_is_not_silenced(db_session, city, monkeypatch):
    engine = db_session.get_bind()
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite busy retry behavior")
    city_id = city.id
    db_session.commit()
    monkeypatch.setattr(production.time, "sleep", lambda _: None)
    with engine.connect() as blocker:
        blocker.exec_driver_sql("UPDATE cities SET wood = wood WHERE id = ?", (city_id,))

        def no_wait(dbapi_connection, *_):
            dbapi_connection.execute("PRAGMA busy_timeout=0")

        event.listen(engine, "checkout", no_wait)
        try:
            with pytest.raises(OperationalError) as error:
                production.recalculate_resources(db_session, city)
            assert error.value.orig.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
        finally:
            event.remove(engine, "checkout", no_wait)
            db_session.connection().exec_driver_sql("PRAGMA busy_timeout=5000")
            db_session.rollback()
            blocker.rollback()


def test_unrelated_database_error_is_not_retried(db_session, city, monkeypatch):
    attempts = []

    def fail(db, _city_id):
        attempts.append(1)
        db.execute(text("SELECT * FROM missing_production_test_table"))

    monkeypatch.setattr(production, "_commit_recalculation_attempt", fail)
    with pytest.raises(DBAPIError) as error:
        production.recalculate_resources(db_session, city)
    assert "missing_production_test_table" in str(error.value)
    assert len(attempts) == 1
    db_session.rollback()
