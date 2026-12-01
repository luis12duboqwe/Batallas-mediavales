"""Regression coverage for SQLite dispatch serialization."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from app import models
from app.services import hero, movement


@pytest.fixture
def dispatch_pair(db_session, city, second_city, monkeypatch):
    engine = db_session.get_bind()
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite WAL dispatch serialization")
    origin_id, target_id = city.id, second_city.id
    db_session.commit()
    with engine.connect() as connection:
        original_journal = connection.exec_driver_sql("PRAGMA journal_mode").scalar()
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    monkeypatch.setattr(movement.anticheat, "check_action_speed", lambda *a, **kw: None)
    monkeypatch.setattr(movement.anticheat, "check_movement_legitimacy", lambda *a, **kw: None)
    monkeypatch.setattr(movement, "_run_dispatch_side_effects", lambda *a, **kw: None)
    try:
        yield sessionmaker(bind=engine, autoflush=False), origin_id, target_id, engine
    finally:
        db_session.rollback()
        if original_journal != "wal":
            engine.dispose()
            with engine.connect() as connection:
                connection.exec_driver_sql(f"PRAGMA journal_mode={original_journal}")


@pytest.mark.parametrize("kind", ["reinforce", "spy", "attack"])
def test_dispatch_cannot_double_reserve_cached_troops_or_hero(dispatch_pair, monkeypatch, kind):
    Session, origin_id, target_id, engine = dispatch_pair
    unit = "spy" if kind == "spy" else "basic_infantry"
    amount = 4
    hero_id = None
    with Session() as db:
        origin = db.get(models.City, origin_id)
        if kind == "attack":
            hero_id = hero.get_hero(db, origin.owner_id, origin.world_id).id
        # Attack has enough troops for both requests; only the hero conflicts.
        db.add(models.Troop(city_id=origin_id, unit_type=unit,
                            quantity=10 if kind == "attack" else 5))
        db.commit()
    held, attempted, release = Event(), Event(), Event()
    original = movement.reserve_dispatch_writer

    def reserve(db):
        result = original(db)
        if current_thread().name == "dispatch-first":
            held.set()
            assert release.wait(15)
        return result

    def observe(_conn, _cursor, statement, _params, _context, _many):
        if current_thread().name == "dispatch-second" and "UPDATE movements" in statement:
            attempted.set()

    def run(name):
        current_thread().name = name
        with Session() as db:
            origin = db.get(models.City, origin_id)
            target = db.get(models.City, target_id)
            cached = db.query(models.Troop).filter_by(city_id=origin_id, unit_type=unit).one()
            cached_hero = db.get(models.Hero, hero_id) if hero_id is not None else None
            assert cached.quantity == (10 if kind == "attack" else 5)
            if cached_hero is not None:
                assert cached_hero.status == "home"
            try:
                movement.send_movement(
                    db, origin, target_id, kind, target_city=target,
                    troops={} if kind == "spy" else {unit: amount},
                    spy_count=amount if kind == "spy" else 0, hero_id=hero_id,
                )
                return "ok"
            except ValueError as exc:
                db.rollback()
                return str(exc)

    monkeypatch.setattr(movement, "reserve_dispatch_writer", reserve)
    event.listen(engine, "before_cursor_execute", observe)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run, "dispatch-first")
            try:
                assert held.wait(15)
                second = pool.submit(run, "dispatch-second")
                assert attempted.wait(15)
            finally:
                release.set()
            assert first.result(timeout=30) == "ok"
            assert second.result(timeout=30) == ("Hero is busy" if kind == "attack" else f"Not enough {unit}")
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", observe)

    with Session() as db:
        troop = db.query(models.Troop).filter_by(city_id=origin_id, unit_type=unit).one()
        assert troop.quantity == (6 if kind == "attack" else 1)
        assert db.query(models.Movement).filter_by(origin_city_id=origin_id, movement_type=kind).count() == 1
        if hero_id is not None:
            assert db.get(models.Hero, hero_id).status == "moving"


def test_dispatch_rejects_cached_world_after_pause(dispatch_pair):
    Session, origin_id, target_id, _ = dispatch_pair
    with Session() as stale:
        origin = stale.get(models.City, origin_id)
        assert origin.world.lifecycle_status == "open"
        with Session() as other:
            world = other.get(models.World, origin.world_id)
            world.lifecycle_status = "paused"
            world.is_active = False
            other.commit()
        with pytest.raises(ValueError, match="World is not open"):
            movement.send_movement(stale, origin, target_id, "reinforce",
                                   troops={"basic_infantry": 1})
        stale.rollback()
    with Session() as db:
        assert db.query(models.Movement).filter_by(origin_city_id=origin_id).count() == 0


def test_dispatch_rejects_mismatched_cached_target(dispatch_pair):
    Session, origin_id, target_id, _ = dispatch_pair
    with Session() as db:
        origin = db.get(models.City, origin_id)
        with pytest.raises(ValueError, match="Target city identity"):
            movement.send_movement(db, origin, target_id, "reinforce",
                                   troops={"basic_infantry": 1}, target_city=origin)
        db.rollback()
    with Session() as db:
        assert db.query(models.Movement).filter_by(origin_city_id=origin_id).count() == 0
