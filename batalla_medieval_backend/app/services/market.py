import logging
import math
from datetime import timedelta
from typing import Dict, List

from fastapi import HTTPException
from sqlalchemy import false, or_, update
from sqlalchemy.orm import Session

from .. import models, schemas
from ..utils import utc_now
from . import anticheat, balance
from . import event as event_service
from . import movement as movement_service
from . import production, world_lifecycle

logger = logging.getLogger(__name__)

# Compatibility aliases. Commerce numbers live only in ``balance``.
COMMERCE_RULES_VERSION = balance.COMMERCE_RULES_VERSION
MARKET_BUILDING_NAME = balance.MARKET_BUILDING_KEY
BASE_MERCHANT_CAPACITY = balance.BASE_MERCHANT_CAPACITY
MERCHANT_CAPACITY = balance.MERCHANT_CAPACITY_PER_LEVEL
TRANSPORT_BASE_SPEED = balance.TRANSPORT_BASE_SPEED
MIN_MARKET_OFFER_AMOUNT = balance.MIN_MARKET_OFFER_AMOUNT
MAX_ACTIVE_MARKET_OFFERS = balance.MAX_ACTIVE_MARKET_OFFERS
MARKET_RATIO_MIN = balance.MARKET_RATIO_MIN
MARKET_RATIO_MAX = balance.MARKET_RATIO_MAX
NPC_TRADE_RATE = balance.NPC_TRADE_RATE
NPC_TRADE_MIN_AMOUNT = balance.NPC_TRADE_MIN_AMOUNT
NPC_TRADE_MAX_AMOUNT = balance.NPC_TRADE_MAX_AMOUNT


def commerce_rules_snapshot() -> Dict[str, object]:
    """Expose the exact BM-0066 commerce contract consumed by this service."""

    return {
        "rules_version": COMMERCE_RULES_VERSION,
        "available_from_start": True,
        "building": MARKET_BUILDING_NAME,
        "base_merchant_capacity": BASE_MERCHANT_CAPACITY,
        "merchant_capacity_per_level": MERCHANT_CAPACITY,
        "transport_base_speed": TRANSPORT_BASE_SPEED,
        "merchant_capacity_released_on_return": True,
        "overflow_returns_to_sender": True,
        "min_offer_amount": MIN_MARKET_OFFER_AMOUNT,
        "max_active_offers": MAX_ACTIVE_MARKET_OFFERS,
        "market_ratio_min": MARKET_RATIO_MIN,
        "market_ratio_max": MARKET_RATIO_MAX,
        "npc_trade_rate": NPC_TRADE_RATE,
        "npc_trade_min_amount": NPC_TRADE_MIN_AMOUNT,
        "npc_trade_max_amount": NPC_TRADE_MAX_AMOUNT,
    }


def _get_market_capacity(city: models.City) -> int:
    market = next((b for b in city.buildings if b.name == MARKET_BUILDING_NAME), None)
    market_level = max(int(market.level), 0) if market else 0
    return BASE_MERCHANT_CAPACITY + market_level * MERCHANT_CAPACITY


def _movement_resource_total(move: models.Movement) -> int:
    resources = move.resources or {}
    return sum(max(int(resources.get(resource, 0) or 0), 0) for resource in production.RESOURCE_FIELDS)


def _get_available_merchants(db: Session, city: models.City) -> int:
    total_capacity = _get_market_capacity(city)

    ongoing_transports = (
        db.query(models.Movement)
        .filter(
            models.Movement.origin_city_id == city.id,
            models.Movement.movement_type == "transport",
            models.Movement.status == "ongoing",
        )
        .populate_existing()
        .all()
    )
    used_capacity = sum(_movement_resource_total(move) for move in ongoing_transports)

    # A merchant remains occupied until the empty/overflow return reaches the
    # original sender. Return movements therefore point *to* this city and
    # persist their reserved capacity as metadata in the movement JSON.
    returning_transports = (
        db.query(models.Movement)
        .filter(
            models.Movement.target_city_id == city.id,
            models.Movement.movement_type == "transport_return",
            models.Movement.status == "ongoing",
        )
        .populate_existing()
        .all()
    )
    used_capacity += sum(
        max(int((move.resources or {}).get("capacity", 0) or 0), 0)
        for move in returning_transports
    )

    active_offers = (
        db.query(models.MarketOffer)
        .filter(models.MarketOffer.city_id == city.id)
        .populate_existing()
        .all()
    )
    used_capacity += sum(max(int(offer.offer_amount), 0) for offer in active_offers)

    return max(0, total_capacity - used_capacity)


def _normalize_transport_resources(resources: Dict[str, int]) -> Dict[str, int]:
    normalized: Dict[str, int] = {}
    for resource, raw_amount in resources.items():
        if resource not in production.RESOURCE_FIELDS:
            raise HTTPException(status_code=400, detail=f"Invalid resource type: {resource}")
        amount = int(raw_amount)
        if amount < 0:
            raise HTTPException(status_code=400, detail="Resource amounts cannot be negative")
        if amount > 0:
            normalized[resource] = amount
    if not normalized:
        raise HTTPException(status_code=400, detail="Transport requires resources")
    return normalized


def _validate_offer_contract(offer: schemas.MarketOfferCreate) -> None:
    if offer.offer_type == offer.request_type:
        raise HTTPException(status_code=400, detail="Offer and requested resources must be different")
    if offer.offer_amount < MIN_MARKET_OFFER_AMOUNT or offer.request_amount < MIN_MARKET_OFFER_AMOUNT:
        raise HTTPException(
            status_code=400,
            detail=f"Market offer amounts must be at least {MIN_MARKET_OFFER_AMOUNT}",
        )
    ratio = float(offer.request_amount) / float(offer.offer_amount)
    if ratio < MARKET_RATIO_MIN or ratio > MARKET_RATIO_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"Market ratio must stay between {MARKET_RATIO_MIN:g} and {MARKET_RATIO_MAX:g}",
        )


def _users_share_alliance(db: Session, *, seller_user_id: int, buyer_user_id: int, world_id: int) -> bool:
    seller_alliances = {
        row.alliance_id
        for row in (
            db.query(models.AllianceMember)
            .join(models.Alliance)
            .filter(
                models.AllianceMember.user_id == seller_user_id,
                models.Alliance.world_id == world_id,
            )
            .all()
        )
    }
    if not seller_alliances:
        return False
    buyer_alliances = {
        row.alliance_id
        for row in (
            db.query(models.AllianceMember)
            .join(models.Alliance)
            .filter(
                models.AllianceMember.user_id == buyer_user_id,
                models.Alliance.world_id == world_id,
            )
            .all()
        )
    }
    return bool(seller_alliances & buyer_alliances)


def _create_transport_uncommitted(
    db: Session,
    *,
    origin_city: models.City,
    target_city: models.City,
    resources: Dict[str, int],
) -> models.Movement:
    """Create a market transport without charging resources or committing.

    The caller must already hold the relevant city locks and reserve the
    resources. Keeping this helper commit-free lets an offer exchange persist
    both directions, the payment and offer consumption in one transaction.
    """

    normalized = _normalize_transport_resources(resources)
    if origin_city.world_id != target_city.world_id:
        raise HTTPException(status_code=400, detail="Target city is not in the same world")
    if origin_city.id == target_city.id:
        raise HTTPException(status_code=400, detail="Origin and target city must be different")
    if target_city.owner_id is None:
        raise HTTPException(status_code=400, detail="Resources can only be transported to player cities")

    modifiers = event_service.get_active_modifiers(db, world_id=origin_city.world_id)
    effective_speed = TRANSPORT_BASE_SPEED * modifiers.get("movement_speed", 1.0)
    world_speed = origin_city.world.speed_modifier if origin_city.world else 1.0
    speed = max(effective_speed * world_speed, 0.01)
    distance = movement_service.calculate_distance(origin_city, target_city)
    arrival_time = utc_now() + timedelta(hours=distance / speed)

    movement = models.Movement(
        origin_city_id=origin_city.id,
        target_city_id=target_city.id,
        movement_type="transport",
        troops={},
        resources=normalized,
        spy_count=0,
        arrival_time=arrival_time,
        speed_used=speed,
        world_id=origin_city.world_id,
        status="ongoing",
    )
    db.add(movement)
    db.flush()
    return movement


def _audit_transport_after_commit(
    db: Session,
    *,
    movement: models.Movement,
    origin_city: models.City,
    target_city: models.City,
) -> None:
    """Run monitoring after the economic transaction is already durable."""

    if not origin_city.owner:
        return
    try:
        anticheat.check_action_speed(db, origin_city.owner, "market_transport")
        anticheat.check_movement_legitimacy(
            db,
            origin_city,
            target_city,
            "transport",
            movement.arrival_time,
            movement.speed_used or TRANSPORT_BASE_SPEED,
        )
    except Exception:
        db.rollback()
        logger.exception(
            "Failed to record market transport anti-cheat telemetry",
            extra={"movement_id": movement.id},
        )


def _reserve_market_city(db: Session, city: models.City) -> models.City:
    """Serialize SQLite market mutations before reading balances or offers.

    PostgreSQL keeps the existing offer-first and sorted city row locks.
    SQLite's FOR UPDATE is a no-op; a no-op DML obtains the database writer
    reservation before any authoritative economic read. Never retry a
    transaction that might already have committed.
    """
    if db.get_bind().dialect.name != "sqlite":
        return city
    city_id, owner_id, world_id = city.id, city.owner_id, city.world_id
    pending = db.new.union(db.deleted).union(
        obj for obj in db.dirty if db.is_modified(obj)
    )
    if any(isinstance(obj, (models.City, models.Building, models.MarketOffer,
                            models.Movement, models.World, models.AllianceMember))
           for obj in pending):
        raise RuntimeError("Pending market economy changes must be resolved by the caller")
    try:
        with db.no_autoflush:
            db.execute(update(models.MarketOffer).where(false())
                       .values(id=models.MarketOffer.id)
                       .execution_options(synchronize_session=False))
        world_lifecycle.require_world_open_http(db, world_id)
        refreshed = (db.query(models.City)
                     .filter_by(id=city_id, owner_id=owner_id, world_id=world_id)
                     .populate_existing().one_or_none())
        if refreshed is None or owner_id is None:
            raise HTTPException(status_code=404, detail="Market city not found")
        db.expire(refreshed, ["buildings", "world", "owner"])
        return refreshed
    except Exception:
        db.rollback()
        raise


def create_offer(
    db: Session, city: models.City, offer: schemas.MarketOfferCreate
) -> models.MarketOffer:
    """Reserve resources for one bounded market offer under the city row lock."""

    _validate_offer_contract(offer)
    city = _reserve_market_city(db, city)
    city, production_gains = production.lock_and_recalculate_resources(db, city)
    db.expire(city, ["buildings"])

    active_offer_count = (
        db.query(models.MarketOffer)
        .filter(models.MarketOffer.city_id == city.id)
        .count()
    )
    if active_offer_count >= MAX_ACTIVE_MARKET_OFFERS:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail=f"Maximum active market offers reached ({MAX_ACTIVE_MARKET_OFFERS})",
        )

    if getattr(city, offer.offer_type) < offer.offer_amount:
        db.rollback()
        raise HTTPException(status_code=400, detail="Insufficient resources")

    available_capacity = _get_available_merchants(db, city)
    if available_capacity < offer.offer_amount:
        db.rollback()
        raise HTTPException(status_code=400, detail="Not enough merchant capacity")

    setattr(
        city,
        offer.offer_type,
        getattr(city, offer.offer_type) - offer.offer_amount,
    )

    db_offer = models.MarketOffer(
        city_id=city.id,
        world_id=city.world_id,
        offer_type=offer.offer_type,
        offer_amount=offer.offer_amount,
        request_type=offer.request_type,
        request_amount=offer.request_amount,
        is_alliance_only=offer.is_alliance_only,
    )
    db.add(db_offer)
    db.commit()
    db.refresh(db_offer)
    production.record_resource_gains(db, city, production_gains)
    return db_offer


def npc_trade(
    db: Session,
    city: models.City,
    offer_type: str,
    request_type: str,
    amount: int,
) -> Dict[str, object]:
    """Bounded instant NPC conversion with an explicit resource sink."""

    amount = int(amount)
    if amount < NPC_TRADE_MIN_AMOUNT or amount > NPC_TRADE_MAX_AMOUNT:
        raise HTTPException(
            status_code=400,
            detail=f"NPC trade amount must be between {NPC_TRADE_MIN_AMOUNT} and {NPC_TRADE_MAX_AMOUNT}",
        )
    if offer_type == request_type:
        raise HTTPException(status_code=400, detail="Resources must be different")
    if offer_type not in production.RESOURCE_FIELDS or request_type not in production.RESOURCE_FIELDS:
        raise HTTPException(status_code=400, detail="Invalid resource type")

    city = _reserve_market_city(db, city)
    city, production_gains = production.lock_and_recalculate_resources(db, city)
    db.expire(city, ["buildings"])

    if _get_available_merchants(db, city) < amount:
        db.rollback()
        raise HTTPException(status_code=400, detail="Not enough merchant capacity")
    if getattr(city, offer_type) < amount:
        db.rollback()
        raise HTTPException(status_code=400, detail="Insufficient resources")

    received_amount = int(math.floor(amount * NPC_TRADE_RATE))
    storage_limit = production.get_storage_limit(city)
    requested_balance = getattr(city, request_type) + received_amount
    if requested_balance > storage_limit:
        db.rollback()
        raise HTTPException(status_code=400, detail="Not enough storage capacity")

    setattr(city, offer_type, getattr(city, offer_type) - amount)
    setattr(city, request_type, requested_balance)

    db.commit()
    db.refresh(city)
    production.record_resource_gains(db, city, production_gains)
    return {
        "rules_version": COMMERCE_RULES_VERSION,
        "offered_resource": offer_type,
        "offered_amount": amount,
        "received_resource": request_type,
        "received_amount": received_amount,
        "rate": NPC_TRADE_RATE,
    }


def get_offers(
    db: Session,
    world_id: int,
    user_id: int = None,
    filter_alliance: bool = False,
    skip: int = 0,
    limit: int = 100,
) -> List[models.MarketOffer]:
    skip = max(int(skip), 0)
    limit = min(max(int(limit), 1), 100)
    query = (
        db.query(models.MarketOffer)
        .join(models.City)
        .filter(models.MarketOffer.world_id == world_id)
    )

    if user_id:
        user_alliance = (
            db.query(models.AllianceMember)
            .join(models.Alliance)
            .filter(
                models.AllianceMember.user_id == user_id,
                models.Alliance.world_id == world_id,
            )
            .first()
        )

        if user_alliance:
            alliance_id = user_alliance.alliance_id

            if filter_alliance:
                query = (
                    query.join(models.User, models.City.owner_id == models.User.id)
                    .join(
                        models.AllianceMember,
                        models.User.id == models.AllianceMember.user_id,
                    )
                    .filter(models.AllianceMember.alliance_id == alliance_id)
                )
            else:
                query = query.join(
                    models.User, models.City.owner_id == models.User.id
                ).outerjoin(
                    models.AllianceMember,
                    models.User.id == models.AllianceMember.user_id,
                )

                query = query.filter(
                    or_(
                        models.MarketOffer.is_alliance_only == False,  # noqa: E712
                        models.AllianceMember.alliance_id == alliance_id,
                    )
                )
        else:
            query = query.filter(models.MarketOffer.is_alliance_only == False)  # noqa: E712
    else:
        query = query.filter(models.MarketOffer.is_alliance_only == False)  # noqa: E712

    return query.offset(skip).limit(limit).all()


def accept_offer(db: Session, buyer_city: models.City, offer_id: int):
    """Atomically consume one authorized offer and create both transports."""

    production_gains: Dict[str, float] = {}
    buyer_city = _reserve_market_city(db, buyer_city)
    try:
        offer = (
            db.query(models.MarketOffer)
            .filter(
                models.MarketOffer.id == offer_id,
                models.MarketOffer.world_id == buyer_city.world_id,
            )
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        if not offer:
            raise HTTPException(status_code=404, detail="Offer not found")

        seller_city_id = offer.city_id
        locked_cities = (
            db.query(models.City)
            .filter(models.City.id.in_([seller_city_id, buyer_city.id]))
            .order_by(models.City.id.asc())
            .with_for_update()
            .populate_existing()
            .all()
        )
        by_id = {city.id: city for city in locked_cities}
        seller_city = by_id.get(seller_city_id)
        locked_buyer = by_id.get(buyer_city.id)
        if seller_city is None or locked_buyer is None:
            raise HTTPException(status_code=404, detail="Market city not found")
        if seller_city.world_id != locked_buyer.world_id:
            raise HTTPException(status_code=400, detail="Offer is not in the same world")
        if seller_city.owner_id is None or locked_buyer.owner_id is None:
            raise HTTPException(status_code=400, detail="Market offers require player cities")
        if seller_city.owner_id == locked_buyer.owner_id:
            raise HTTPException(status_code=400, detail="Cannot accept your own offer")
        if offer.is_alliance_only and not _users_share_alliance(
            db,
            seller_user_id=seller_city.owner_id,
            buyer_user_id=locked_buyer.owner_id,
            world_id=locked_buyer.world_id,
        ):
            raise HTTPException(status_code=403, detail="Offer is restricted to the seller alliance")

        locked_buyer, production_gains = production.recalculate_resources(
            db,
            locked_buyer,
            return_gains=True,
            commit=False,
        )
        db.expire(locked_buyer, ["buildings"])

        payment = {offer.request_type: offer.request_amount}
        if not production.check_cost(locked_buyer, payment):
            raise HTTPException(status_code=400, detail="Insufficient resources to pay")

        available_capacity = _get_available_merchants(db, locked_buyer)
        if available_capacity < offer.request_amount:
            raise HTTPException(status_code=400, detail="Not enough merchant capacity")

        production.pay_cost(locked_buyer, payment)

        seller_resources = {offer.offer_type: offer.offer_amount}
        buyer_resources = payment.copy()
        db.delete(offer)
        db.flush()

        seller_movement = _create_transport_uncommitted(
            db,
            origin_city=seller_city,
            target_city=locked_buyer,
            resources=seller_resources,
        )
        buyer_movement = _create_transport_uncommitted(
            db,
            origin_city=locked_buyer,
            target_city=seller_city,
            resources=buyer_resources,
        )

        db.commit()
        db.refresh(seller_movement)
        db.refresh(buyer_movement)
    except Exception:
        db.rollback()
        raise

    production.record_resource_gains(db, locked_buyer, production_gains)
    _audit_transport_after_commit(
        db,
        movement=seller_movement,
        origin_city=seller_city,
        target_city=locked_buyer,
    )
    _audit_transport_after_commit(
        db,
        movement=buyer_movement,
        origin_city=locked_buyer,
        target_city=seller_city,
    )
    return seller_movement, buyer_movement


def cancel_offer(db: Session, city: models.City, offer_id: int):
    """Cancel and refund an offer exactly once."""

    city = _reserve_market_city(db, city)
    offer = (
        db.query(models.MarketOffer)
        .filter(
            models.MarketOffer.id == offer_id,
            models.MarketOffer.world_id == city.world_id,
        )
        .with_for_update()
        .populate_existing()
        .first()
    )
    if not offer:
        db.rollback()
        raise HTTPException(status_code=404, detail="Offer not found")

    if offer.city_id != city.id:
        db.rollback()
        raise HTTPException(status_code=403, detail="Not your offer")

    city, production_gains = production.lock_and_recalculate_resources(db, city)
    setattr(city, offer.offer_type, getattr(city, offer.offer_type) + offer.offer_amount)

    db.delete(offer)
    db.commit()
    production.record_resource_gains(db, city, production_gains)


def send_resources(
    db: Session, origin_city: models.City, request: schemas.TransportRequest
):
    """Reserve resources and create one bounded transport in one transaction.

    Both city rows are locked in deterministic id order. Reciprocal transports
    (A→B and B→A) therefore cannot deadlock while PostgreSQL checks the movement
    foreign keys during insert.
    """

    resources = {
        "wood": request.wood,
        "stone": request.stone,
        "iron": request.iron,
        "gold": request.gold,
    }
    normalized = _normalize_transport_resources(resources)
    total_amount = sum(normalized.values())
    production_gains: Dict[str, float] = {}

    origin_city = _reserve_market_city(db, origin_city)
    try:
        if request.target_city_id == origin_city.id:
            raise HTTPException(status_code=400, detail="Origin and target city must be different")

        locked_cities = (
            db.query(models.City)
            .filter(models.City.id.in_([origin_city.id, request.target_city_id]))
            .order_by(models.City.id.asc())
            .with_for_update()
            .populate_existing()
            .all()
        )
        by_id = {city.id: city for city in locked_cities}
        locked_origin = by_id.get(origin_city.id)
        target_city = by_id.get(request.target_city_id)
        if locked_origin is None:
            raise HTTPException(status_code=404, detail="Origin city not found")
        if target_city is None:
            raise HTTPException(status_code=404, detail="Target city not found")
        if target_city.world_id != locked_origin.world_id:
            raise HTTPException(status_code=400, detail="Target city is not in the same world")
        if target_city.owner_id is None:
            raise HTTPException(status_code=400, detail="Resources can only be transported to player cities")

        locked_origin, production_gains = production.recalculate_resources(
            db,
            locked_origin,
            return_gains=True,
            commit=False,
        )
        db.expire(locked_origin, ["buildings"])

        if not production.check_cost(locked_origin, normalized):
            raise HTTPException(status_code=400, detail="Insufficient resources")

        available_capacity = _get_available_merchants(db, locked_origin)
        if available_capacity < total_amount:
            raise HTTPException(status_code=400, detail="Not enough merchant capacity")

        production.pay_cost(locked_origin, normalized)
        movement = _create_transport_uncommitted(
            db,
            origin_city=locked_origin,
            target_city=target_city,
            resources=normalized,
        )
        db.commit()
        db.refresh(movement)
    except Exception:
        db.rollback()
        raise

    production.record_resource_gains(db, locked_origin, production_gains)
    _audit_transport_after_commit(
        db,
        movement=movement,
        origin_city=locked_origin,
        target_city=target_city,
    )
    return movement