"""Deterministic SQLite market writer races; PostgreSQL tests stay separate."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event, current_thread

import pytest
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from app import models, schemas
from app.services import market, movement, production, queue

NOW = datetime(2026, 8, 18, 19, 0, tzinfo=timezone.utc)


@pytest.fixture
def market_pair(db_session, city, monkeypatch):
    engine = db_session.get_bind()
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite WAL market serialization")
    db_session.commit()
    with engine.connect() as connection:
        original_journal = connection.exec_driver_sql("PRAGMA journal_mode").scalar()
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    user = models.User(username="market_race_buyer", email="market_race@example.com",
                       hashed_password="placeholder", is_verified=True)
    db_session.add(user)
    db_session.flush()
    buyer = models.City(name="Market buyer", owner_id=user.id, world_id=city.world_id,
                        x=35, y=36, wood=1000, stone=1000, iron=1000, gold=1000,
                        last_production=NOW)
    db_session.add(buyer)
    db_session.flush()
    for row in (city, buyer):
        row.wood = row.stone = row.iron = row.gold = 1000
        row.last_production = NOW
        db_session.add(models.Building(city_id=row.id, name="market", level=2))
    db_session.commit()
    monkeypatch.setattr(production, "utc_now", lambda: NOW)
    monkeypatch.setattr(market, "utc_now", lambda: NOW)
    monkeypatch.setattr(market, "_audit_transport_after_commit", lambda *a, **kw: None)
    monkeypatch.setattr(production, "record_resource_gains", lambda *a, **kw: None)
    try:
        yield sessionmaker(bind=engine, autoflush=False), city.id, buyer.id, engine
    finally:
        db_session.rollback()
        if original_journal != "wal":
            engine.dispose()
            with engine.connect() as connection:
                connection.exec_driver_sql(f"PRAGMA journal_mode={original_journal}")


def _race(monkeypatch, engine, first, second, *, owner=market,
          reservation='_reserve_market_city', statement_fragment='UPDATE market_offers'):
    held, attempted, release = Event(), Event(), Event()
    original = getattr(owner, reservation)

    def reserve(*args, **kwargs):
        result = original(*args, **kwargs)
        if current_thread().name == "market-first":
            held.set()
            assert release.wait(15)
        return result

    def observe(_conn, _cursor, statement, _params, _context, _many):
        if current_thread().name == "market-second" and statement_fragment in statement:
            attempted.set()

    def invoke(name, work):
        current_thread().name = name
        try:
            work()
            return "ok"
        except HTTPException as error:
            return error.status_code

    monkeypatch.setattr(owner, reservation, reserve)
    event.listen(engine, "before_cursor_execute", observe)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(invoke, "market-first", first)
            assert held.wait(15)
            b = pool.submit(invoke, "market-second", second)
            try:
                assert attempted.wait(15)
            finally:
                release.set()
            return a.result(timeout=30), b.result(timeout=30)
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", observe)


@pytest.mark.parametrize("first_accept,second_accept", [(False,False),(True,False),(False,True),(True,True)])
def test_offer_consumed_once_with_concurrent_accept_or_cancel(
        market_pair, monkeypatch, first_accept, second_accept):
    Session, seller_id, buyer_id, engine = market_pair
    with Session() as db:
        offer = market.create_offer(db, db.get(models.City, seller_id),
                                   schemas.MarketOfferCreate(offer_type="wood", offer_amount=100,
                                                             request_type="gold", request_amount=50))
        offer_id = offer.id

    def operation(accept):
        with Session() as db:
            # Both callers deliberately cache the offer before obtaining the writer.
            db.get(models.MarketOffer, offer_id)
            if accept:
                market.accept_offer(db, db.get(models.City, buyer_id), offer_id)
            else:
                market.cancel_offer(db, db.get(models.City, seller_id), offer_id)

    assert _race(monkeypatch, engine, lambda: operation(first_accept),
                 lambda: operation(second_accept)) == ("ok", 404)
    with Session() as db:
        assert db.get(models.MarketOffer, offer_id) is None
        assert db.get(models.City, seller_id).wood == (900 if first_accept else 1000)
        assert db.get(models.City, buyer_id).gold == (950 if first_accept else 1000)
        assert db.query(models.Movement).filter_by(movement_type="transport").count() == (2 if first_accept else 0)


@pytest.mark.parametrize("first_kind,second_kind", [("offer","offer"),("transport","transport"),
                                                   ("npc","offer"),("offer","transport")])
def test_market_mutations_cannot_spend_same_balance_twice(market_pair, monkeypatch,
                                                          first_kind, second_kind):
    Session, seller_id, buyer_id, engine = market_pair
    with Session() as db:
        db.get(models.City, seller_id).wood = 150
        db.commit()

    def operation(kind):
        with Session() as db:
            city = db.get(models.City, seller_id)
            if kind == "offer":
                market.create_offer(db, city, schemas.MarketOfferCreate(
                    offer_type="wood", offer_amount=100, request_type="gold", request_amount=100))
            elif kind == "transport":
                market.send_resources(db, city, schemas.TransportRequest(target_city_id=buyer_id, wood=100))
            else:
                market.npc_trade(db, city, "wood", "stone", 100)

    assert _race(monkeypatch, engine, lambda: operation(first_kind),
                 lambda: operation(second_kind)) == ("ok",400)
    with Session() as db:
        assert db.get(models.City, seller_id).wood == 50
        assert db.query(models.MarketOffer).count() == int(first_kind == "offer")
        assert db.query(models.Movement).filter_by(movement_type="transport").count() == int(first_kind == "transport")


def _due_transports(Session, seller_id, buyer_id, amounts):
    with Session() as db:
        ids = []
        for amount in amounts:
            row = models.Movement(
                origin_city_id=seller_id, target_city_id=buyer_id,
                movement_type="transport", troops={}, resources={"wood": amount},
                arrival_time=NOW - timedelta(seconds=1), speed_used=1.0,
                world_id=db.get(models.City, seller_id).world_id, status="ongoing",
            )
            db.add(row)
            db.flush()
            ids.append(row.id)
        db.commit()
        return ids


@pytest.mark.parametrize("initial,delivered,overflow", [(1000,200,0),(4900,100,100)])
def test_batch_deliveries_preserve_credit_and_overflow(market_pair, monkeypatch,
                                                        initial, delivered, overflow):
    Session, seller_id, buyer_id, _ = market_pair
    monkeypatch.setattr(movement, "utc_now", lambda: NOW)
    monkeypatch.setattr(movement, "_run_resolution_effect", lambda *_: None)
    with Session() as db:
        db.get(models.City, buyer_id).wood = initial
        db.commit()
    ids = _due_transports(Session, seller_id, buyer_id, [100,100])
    with Session() as db:
        assert db.autoflush is False
        assert [row.id for row in movement.resolve_due_movements(db)] == ids
        assert movement.resolve_due_movements(db) == []
    with Session() as db:
        assert db.get(models.City, buyer_id).wood == initial + delivered
        returns = db.query(models.Movement).filter_by(movement_type="transport_return").all()
        assert len(returns) == 2
        assert sum(row.resources.get("wood", 0) for row in returns) == overflow
        assert sum(row.resources["capacity"] for row in returns) == 200


def test_concurrent_resolvers_credit_cargo_once(market_pair, monkeypatch):
    Session, seller_id, buyer_id, engine = market_pair
    monkeypatch.setattr(movement, "utc_now", lambda: NOW)
    monkeypatch.setattr(movement, "_run_resolution_effect", lambda *_: None)
    ids = _due_transports(Session, seller_id, buyer_id, [100])
    resolved = []
    def process():
        with Session() as db:
            resolved.append([row.id for row in movement.resolve_due_movements(db)])
    assert _race(monkeypatch, engine, process, process, owner=movement,
                 reservation="_reserve_movement_writer",
                 statement_fragment="UPDATE movements") == ("ok", "ok")
    assert sorted(resolved, key=len) == [[], ids]
    with Session() as db:
        assert db.get(models.City, buyer_id).wood == 1100
        assert db.query(models.Movement).filter_by(movement_type="transport_return").count() == 1
        assert db.get(models.Movement, ids[0]).status == "completed"


def test_worker_settlement_resolves_only_claimed_ids(market_pair, monkeypatch):
    Session, seller_id, buyer_id, _ = market_pair
    monkeypatch.setattr(movement, "utc_now", lambda: NOW)
    monkeypatch.setattr(movement, "_run_resolution_effect", lambda *_: None)
    ids = _due_transports(Session, seller_id, buyer_id, [100,100])
    with Session() as db:
        second = db.get(models.Movement, ids[1])
        second.arrival_time = NOW + timedelta(seconds=1)
        db.commit()
        settlements, claimed = queue._settle_due_movement_economy(db, now=NOW)
        assert claimed == [ids[0]]
        assert {item[0] for item in settlements} == {seller_id, buyer_id}
        # Advancing the resolver clock must not include unclaimed work.
        assert [row.id for row in movement.resolve_due_movements(
            db, now=NOW + timedelta(seconds=2), movement_ids=claimed)] == [ids[0]]
    with Session() as db:
        assert db.get(models.Movement, ids[1]).status == "ongoing"
        assert db.get(models.City, buyer_id).wood == 1100
