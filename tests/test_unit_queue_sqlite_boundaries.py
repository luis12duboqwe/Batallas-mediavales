import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app import models
from app.services import balance, research, troops
from test_building_sqlite_transactions import (
    _hold_first_reservation, _run_pair, transactions,
)


@pytest.mark.parametrize("kind", ["research", "troop"])
def test_creation_revalidates_owner_after_writer_reservation(
    transactions, db_session, monkeypatch, kind
):
    Session, city_id, _, _ = transactions
    new_owner = models.User(username="new-owner", email="new-owner@example.com", hashed_password="placeholder")
    db_session.add(new_owner)
    db_session.commit()
    owner_id = new_owner.id
    service = research if kind == "research" else troops
    original = service._reserve_sqlite_writer

    def transfer_then_reserve(db):
        with Session() as other:
            other.get(models.City, city_id).owner_id = owner_id
            other.commit()
        return original(db)

    monkeypatch.setattr(service, "_reserve_sqlite_writer", transfer_then_reserve)
    with Session() as db:
        with pytest.raises(ValueError, match="City not found"):
            city = db.get(models.City, city_id)
            if kind == "research":
                research.queue_research(db, city, "heavy_infantry")
            else:
                troops.queue_training(db, city, "basic_infantry", 1)
    db_session.expire_all()
    assert db_session.get(models.City, city_id).owner_id == owner_id
    assert db_session.query(models.ResearchQueue).count() == 0
    assert db_session.query(models.TroopQueue).count() == 0


@pytest.mark.parametrize("kind", ["research", "troop"])
def test_creation_does_not_promote_stale_wal_snapshot(transactions, kind):
    Session, city_id, _, _ = transactions
    with Session() as stale, Session() as other:
        stale.execute(text("BEGIN"))
        city = stale.get(models.City, city_id)
        other.execute(text("UPDATE cities SET wood = wood - 100 WHERE id = :id"), {"id": city_id})
        other.commit()
        with pytest.raises(OperationalError) as error:
            if kind == "research":
                research.queue_research(stale, city, "heavy_infantry")
            else:
                troops.queue_training(stale, city, "basic_infantry", 1)
        assert error.value.orig.sqlite_errorname == "SQLITE_BUSY_SNAPSHOT"
        stale.rollback()
    with Session() as check:
        assert check.get(models.City, city_id).wood == pytest.approx(900)
        assert check.query(models.ResearchQueue).count() == 0
        assert check.query(models.TroopQueue).count() == 0


@pytest.mark.parametrize("kind", ["research", "troop"])
def test_creation_rejects_pending_stale_city_before_autoflush(transactions, kind):
    Session, city_id, _, _ = transactions
    with Session(autoflush=True) as stale, Session() as other:
        city = stale.get(models.City, city_id)
        city.wood = 900
        other.execute(text("UPDATE cities SET wood = 700 WHERE id = :id"), {"id": city_id})
        other.commit()
        stale.execute(text("BEGIN"))
        with pytest.raises(RuntimeError, match="Pending building economy"):
            if kind == "research":
                research.queue_research(stale, city, "heavy_infantry")
            else:
                troops.queue_training(stale, city, "basic_infantry", 1)
        stale.rollback()
    with Session() as check:
        assert check.get(models.City, city_id).wood == pytest.approx(700)


def test_training_and_research_cannot_spend_same_resources(transactions, db_session, monkeypatch):
    Session, city_id, _, engine = transactions
    city = db_session.get(models.City, city_id)
    city.wood = 500
    db_session.add_all([
        models.Building(city_id=city_id, name="academy", level=1),
        models.Building(city_id=city_id, name="barracks", level=3),
    ])
    db_session.commit()
    events = _hold_first_reservation(monkeypatch, engine, "UPDATE building_queue")

    def train():
        with Session() as db:
            return troops.queue_training(db, db.get(models.City, city_id), "basic_infantry", 1).paid_cost

    def research_once():
        with Session() as db:
            try:
                research.queue_research(db, db.get(models.City, city_id), "heavy_infantry")
            except ValueError as error:
                return str(error)

    cost, rejected = _run_pair(train, research_once, events, engine)
    assert rejected == "Insufficient resources"
    db_session.expire_all()
    assert db_session.query(models.TroopQueue).filter_by(city_id=city_id).count() == 1
    assert db_session.query(models.ResearchQueue).filter_by(city_id=city_id).count() == 0
    city = db_session.get(models.City, city_id)
    for resource, rate in balance.PRODUCTION_RATES_PER_HOUR.items():
        initial = 500 if resource == "wood" else 1000
        assert getattr(city, resource) == pytest.approx(initial + rate - cost.get(resource, 0))


@pytest.mark.parametrize("kind", ["research", "troop"])
def test_creation_rejects_pending_other_unit_changes(transactions, db_session, kind):
    Session, city_id, _, _ = transactions
    row = (
        models.Troop(city_id=city_id, unit_type="basic_infantry", quantity=10)
        if kind == "research"
        else models.Research(city_id=city_id, tech_name="heavy_infantry", level=1)
    )
    db_session.add(row)
    db_session.commit()
    with Session() as stale, Session() as other:
        if kind == "research":
            unit = stale.query(models.Troop).filter_by(city_id=city_id).one()
            other.query(models.Troop).filter_by(city_id=city_id).one().quantity = 20
            other.commit()
            unit.quantity = 9
        else:
            unit = stale.query(models.Research).filter_by(city_id=city_id).one()
            other.query(models.Research).filter_by(city_id=city_id).one().level = 2
            other.commit()
            unit.level = 3
        with pytest.raises(RuntimeError, match="Pending unit changes"):
            city = stale.get(models.City, city_id)
            if kind == "research":
                research.queue_research(stale, city, "heavy_infantry")
            else:
                troops.queue_training(stale, city, "basic_infantry", 1)
        stale.rollback()
    with Session() as check:
        if kind == "research":
            assert check.query(models.Troop).filter_by(city_id=city_id).one().quantity == 20
        else:
            assert check.query(models.Research).filter_by(city_id=city_id).one().level == 2
