"""Building service utilities for handling upgrades and queues."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Dict, List

from sqlalchemy import false, update
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, selectinload

from .. import models
from ..utils import utc_now
from . import achievement as achievement_service
from . import balance
from . import expansion as expansion_service
from . import notification as notification_service
from . import premium as premium_service
from . import production, quest as quest_service, ranking, world_lifecycle
from . import wonder_funding

logger = logging.getLogger(__name__)

# Compatibility aliases. Balance literals live only in ``balance``.
BUILDING_COSTS = balance.BUILDING_COSTS
BUILDING_PREREQUISITES = balance.BUILDING_PREREQUISITES
BASE_BUILD_TIME_SECONDS = balance.BASE_BUILD_TIME_SECONDS
REFUND_FACTOR = balance.QUEUE_REFUND_FACTOR


@lru_cache(maxsize=1)
def get_building_costs() -> Dict[str, Dict[str, float]]:
    """Return cached building cost definitions."""

    return BUILDING_COSTS


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _building_allowed(city: models.City, building_name: str) -> bool:
    if getattr(city, "settlement_type", "city") != "camp":
        return True
    return building_name in balance.CAMP_ALLOWED_BUILDINGS


def calculate_upgrade_cost(building_name: str, target_level: int) -> Dict[str, float]:
    """Return the canonical cost for reaching ``target_level``."""

    return balance.get_building_cost(building_name, target_level)


def calculate_build_time(building_name: str, target_level: int) -> int:
    """Return the canonical duration for one target building level."""

    return balance.get_building_build_time(building_name, target_level)


def get_available_buildings(db: Session, city: models.City) -> List[dict]:
    """Return server-authoritative quotes for buildings valid for a settlement."""

    existing_map = {building.name: building for building in city.buildings}
    world = db.get(models.World, city.world_id)
    wonder_v2 = world.wonder_rules_version == balance.WONDER_ALLIANCE_RULES
    result = []

    for name in balance.BUILDING_ORDER:
        if not _building_allowed(city, name):
            continue
        building = existing_map.get(name)
        current_level = int(building.level) if building else 0
        max_level = balance.get_building_max_level(name)
        target_level = current_level + 1
        is_max_level = current_level >= max_level
        if not is_max_level and name == "world_wonder" and wonder_v2:
            cost = balance.get_wonder_cost(target_level, world.wonder_rules_version)
            build_time = balance.get_wonder_build_time(target_level, world.wonder_rules_version)
        else:
            cost = {} if is_max_level else calculate_upgrade_cost(name, target_level)
            build_time = 0 if is_max_level else calculate_build_time(name, target_level)

        prereqs = BUILDING_PREREQUISITES.get(name, {})
        requirements_met = all(
            existing_map.get(req_name) is not None
            and existing_map[req_name].level >= req_level
            for req_name, req_level in prereqs.items()
        )

        funded = True
        if name == "world_wonder" and wonder_v2 and not is_max_level:
            alliance_id = wonder_funding._member_alliance(db, city.owner_id, city.world_id)
            project = (
                wonder_funding._project(db, city, target_level, alliance_id)
                if alliance_id is not None else None
            )
            funded = bool(project and project.status == "ready" and all(
                getattr(project, f"funded_{res}") == cost[res]
                for res in balance.RESOURCE_FIELDS
            ))

        result.append(
            {
                "name": name,
                "display_name": balance.BUILDING_DISPLAY_NAMES[name],
                "description": balance.BUILDING_DESCRIPTIONS[name],
                "level": current_level,
                "max_level": max_level,
                "is_max_level": is_max_level,
                "can_upgrade": requirements_met and not is_max_level and funded,
                "cost": cost,
                "requirements_met": requirements_met,
                "requirements": prereqs,
                "build_time": build_time,
                "effect": balance.get_building_effect_definition(name),
            }
        )

    return result


def queue_upgrade(db: Session, city: models.City, building_name: str) -> models.BuildingQueue:
    """Quote, pay and queue one building target level atomically."""

    world_lifecycle.require_world_open(db, city.world_id)
    if building_name not in BUILDING_COSTS:
        raise ValueError(f"Unknown building type: {building_name}")
    if not _building_allowed(city, building_name):
        raise ValueError("Building is not available in camps")

    _reject_pending_economy(db)
    city_id, owner_id, world_id = city.id, city.owner_id, city.world_id
    status = premium_service.get_or_create_status(db, city.owner)

    owned_reservation = _reserve_sqlite_writer(db)
    try:
        if db.get_bind().dialect.name == "sqlite":
            db.flush()
            city = db.query(models.City).filter_by(
                id=city_id, owner_id=owner_id, world_id=world_id
            ).populate_existing().one_or_none()
            if city is None:
                raise ValueError("City not found")
            if not db.is_modified(status):
                db.refresh(status)
        world_lifecycle.require_world_open(db, world_id)
        if not _building_allowed(city, building_name):
            raise ValueError("Building is not available in camps")
    except ValueError:
        if owned_reservation:
            db.rollback()
        raise

    city, production_gains = production.lock_and_recalculate_resources(db, city)
    db.expire(city, ["buildings"])

    existing_queue = (
        db.query(models.BuildingQueue)
        .filter(models.BuildingQueue.city_id == city.id)
        .count()
    )
    allowed_slots = premium_service.get_build_queue_limit(status)
    if existing_queue >= allowed_slots:
        db.rollback()
        raise ValueError("No building queue slots available")

    already_queued = (
        db.query(models.BuildingQueue)
        .filter(
            models.BuildingQueue.city_id == city.id,
            models.BuildingQueue.building_type == building_name,
        )
        .first()
    )
    if already_queued:
        db.rollback()
        raise ValueError("Building upgrade already queued")

    building = (
        db.query(models.Building)
        .options(selectinload(models.Building.city))
        .filter(
            models.Building.city_id == city.id,
            models.Building.name == building_name,
        )
        .first()
    )
    current_level = int(building.level) if building else 0
    max_level = balance.get_building_max_level(building_name)
    if current_level >= max_level:
        db.rollback()
        raise ValueError(f"Maximum building level is {max_level}")

    prereqs = BUILDING_PREREQUISITES.get(building_name, {})
    if prereqs:
        existing_buildings = {b.name: b.level for b in city.buildings}
        for req_name, req_level in prereqs.items():
            if existing_buildings.get(req_name, 0) < req_level:
                db.rollback()
                raise ValueError(
                    f"Prerequisite not met: {req_name} level {req_level} required"
                )

    if not building:
        building = models.Building(city_id=city.id, name=building_name, level=0)
        db.add(building)
        db.flush()

    target_level = int(building.level) + 1
    world = db.get(models.World, city.world_id)
    wonder_v2 = building_name == "world_wonder" and (
        world.wonder_rules_version == balance.WONDER_ALLIANCE_RULES
    )
    if wonder_v2:
        # No new resource charge: previous contributions were debited and
        # recorded in the persistent alliance escrow ledger.
        try:
            project = wonder_funding.require_funded_project(db, city, target_level)
        except ValueError:
            # A rejected queue must not leave a transient Building row in the
            # caller's session, even when invoked outside an HTTP request.
            db.rollback()
            raise
        project.status = "queued"
        cost = {}
        build_time = balance.get_wonder_build_time(target_level, world.wonder_rules_version)
    else:
        cost = calculate_upgrade_cost(building_name, target_level)
        if not production.check_cost(city, cost):
            db.rollback()
            raise ValueError("Insufficient resources")
        production.pay_cost(city, cost)
        build_time = calculate_build_time(building_name, target_level)

    finish_time = utc_now() + timedelta(seconds=build_time)
    queue_entry = models.BuildingQueue(
        city_id=city.id,
        building_type=building_name,
        target_level=target_level,
        finish_time=finish_time,
        paid_cost={resource: float(amount) for resource, amount in cost.items()},
    )
    db.add(queue_entry)
    db.commit()
    db.refresh(queue_entry)

    production.record_resource_gains(db, city, production_gains)
    logger.info(
        "building_upgrade_queued",
        extra={
            "city_id": city.id,
            "building": building_name,
            "target_level": target_level,
            "paid_cost": queue_entry.paid_cost,
            "finish_time": finish_time.isoformat(),
        },
    )
    return queue_entry


def _run_completion_side_effects(db: Session, info: dict) -> None:
    """Run non-authoritative progress/notification effects after queue commit."""

    owner_id = info.get("owner_id")
    world_id = info.get("world_id")
    if not owner_id or not world_id:
        return

    user = db.query(models.User).filter(models.User.id == owner_id).first()
    if not user:
        return

    try:
        quest_service.handle_event(
            db,
            user,
            "building_finished",
            {
                "building_type": info["building_type"],
                "level": info["target_level"],
            },
        )
        achievement_service.update_achievement_progress(
            db,
            owner_id,
            world_id,
            "build_level",
            absolute_value=info["target_level"],
        )
        ranking.recalculate_player_and_alliance_scores(db, owner_id, world_id)
        if info.get("world_won"):
            notification_service.create_notification(
                db,
                user,
                title="¡Victoria!",
                body="¡Has completado la Maravilla del Mundo y ganado el servidor!",
                notification_type="world_won",
            )
    except Exception:
        db.rollback()
        logger.exception(
            "building_completion_side_effect_failed",
            extra={
                "city_id": info["city_id"],
                "building": info["building_type"],
                "target_level": info["target_level"],
            },
        )


def _reject_pending_economy(db: Session) -> None:
    if db.get_bind().dialect.name != "sqlite":
        return
    pending = db.new.union(db.deleted).union(
        obj for obj in db.dirty if db.is_modified(obj)
    )
    if any(isinstance(obj, (models.City, models.Building, models.BuildingQueue)) for obj in pending):
        raise RuntimeError("Pending building economy changes must be resolved by the caller")


def _reserve_sqlite_writer(db: Session) -> bool:
    bind = db.get_bind()
    if bind.dialect.name == "sqlite":
        _reject_pending_economy(db)
        transaction = db.get_transaction()
        external_transaction = isinstance(bind, Connection) and bind.in_transaction()
        connection = db.connection()
        owned = not connection.connection.driver_connection.in_transaction and not (
            db.new or db.dirty or db.deleted
        ) and not external_transaction and (
            transaction is None or transaction.origin.name == "AUTOBEGIN"
        )
        with db.no_autoflush:
            db.execute(
                update(models.BuildingQueue)
                .where(false())
                .values(id=models.BuildingQueue.id)
                .execution_options(synchronize_session=False)
            )
        return owned
    return False


def process_building_queues(db: Session) -> List[dict]:
    """Finalize each due queue at most once across concurrent processors."""

    now = utc_now()
    query = (
        db.query(models.BuildingQueue)
        .filter(
            models.BuildingQueue.finish_time <= now,
            models.BuildingQueue.city_id.in_(
                db.query(models.City.id).filter(
                    models.City.world_id.in_(
                        db.query(models.World.id).filter(models.World.lifecycle_status == "open")
                    )
                )
            ),
        )
        .options(selectinload(models.BuildingQueue.city))
        .order_by(models.BuildingQueue.id.asc())
        .with_for_update(skip_locked=True)
    )
    if db.get_bind().dialect.name == "sqlite" and query.first() is None:
        return []
    owned_reservation = _reserve_sqlite_writer(db)
    if db.get_bind().dialect.name == "sqlite":
        db.flush()
        query = query.populate_existing()
    finished_queues = query.all()
    if not finished_queues:
        if owned_reservation:
            db.rollback()
        return []

    finished_info: List[dict] = []
    for queue_entry in finished_queues:
        city = queue_entry.city
        if city is None:
            logger.error(
                "building_queue_missing_city",
                extra={"queue_id": queue_entry.id, "city_id": queue_entry.city_id},
            )
            db.delete(queue_entry)
            continue

        building = (
            db.query(models.Building)
            .filter(
                models.Building.city_id == queue_entry.city_id,
                models.Building.name == queue_entry.building_type,
            )
            .with_for_update()
            .one_or_none()
        )
        if building is None:
            building = models.Building(
                city_id=queue_entry.city_id,
                name=queue_entry.building_type,
                level=0,
            )
            db.add(building)
            db.flush()

        # A fabricated/stale v2 queue must never increment the Wonder or close
        # the world without an existing, owner-pinned, already-paid escrow.
        funding_project = None
        if queue_entry.building_type == "world_wonder":
            queue_world = db.get(models.World, city.world_id)
            if queue_world.wonder_rules_version == balance.WONDER_ALLIANCE_RULES:
                funding_project = wonder_funding.queued_project_for_completion(
                    db, city, int(queue_entry.target_level)
                )
                if funding_project is None:
                    logger.error("wonder_queue_missing_owner_pinned_financing", extra={"queue_id": queue_entry.id})
                    continue

        maximum = balance.get_building_max_level(queue_entry.building_type)
        previous_level = int(building.level)
        target_level = min(int(queue_entry.target_level), maximum)
        building.level = max(previous_level, target_level)
        expansion_points_awarded = 0
        if building.level > previous_level:
            expansion_points_awarded = expansion_service.award_expansion_points_for_building(
                db,
                city,
                building.name,
            )

        world_won = False
        if funding_project is not None:
            funding_project.status = "completed"
        if building.name == "world_wonder" and building.level >= maximum:
            world = (
                db.query(models.World)
                .filter(models.World.id == city.world_id)
                .with_for_update()
                .one_or_none()
            )
            if world and world_lifecycle.status_of(world) == "open":
                world.is_active = False
                world.lifecycle_status = "closed"
                world.lifecycle_changed_at = now
                world.pause_started_at = None
                if world.ended_at is None:
                    world.ended_at = now
                world.winner_id = city.owner_id
                if world.wonder_rules_version == balance.WONDER_ALLIANCE_RULES:
                    # Sponsor alliance was pinned when the resources were
                    # deposited: changing membership cannot steal the win.
                    world.winner_alliance_id = funding_project.alliance_id
                world_won = True

        finished_info.append(
            {
                "city_id": queue_entry.city_id,
                "building_type": queue_entry.building_type,
                "target_level": building.level,
                "owner_id": city.owner_id,
                "world_id": city.world_id,
                "world_won": world_won,
                "expansion_points_awarded": expansion_points_awarded,
            }
        )
        db.delete(queue_entry)

    db.commit()

    for info in finished_info:
        _run_completion_side_effects(db, info)

    if finished_info:
        logger.info(
            "building_queues_completed",
            extra={
                "count": len(finished_info),
                "cities": [item["city_id"] for item in finished_info],
                "expansion_points_awarded": sum(
                    item["expansion_points_awarded"] for item in finished_info
                ),
            },
        )

    return [
        {
            "city_id": info["city_id"],
            "building_type": info["building_type"],
            "target_level": info["target_level"],
        }
        for info in finished_info
    ]


def cancel_building_queue(db: Session, queue_id: int, user_id: int) -> bool:
    """Cancel a future queue and refund 80% of the exact recorded payment."""

    query = (
        db.query(models.BuildingQueue)
        .join(models.City)
        .filter(
            models.BuildingQueue.id == queue_id,
            models.City.owner_id == user_id,
        )
        .with_for_update()
    )
    if db.get_bind().dialect.name == "sqlite" and query.first() is None:
        return False
    owned_reservation = _reserve_sqlite_writer(db)
    if db.get_bind().dialect.name == "sqlite":
        db.flush()
        query = query.populate_existing()
    queue_entry = query.first()
    if not queue_entry:
        if owned_reservation:
            db.rollback()
        return False

    queue_city = db.query(models.City).filter(models.City.id == queue_entry.city_id).one()
    try:
        world_lifecycle.require_world_open(db, queue_city.world_id)
    except ValueError:
        if owned_reservation:
            db.rollback()
        raise

    if _as_utc(queue_entry.finish_time) <= _as_utc(utc_now()):
        db.rollback()
        raise ValueError("Completed building queue can no longer be cancelled")

    city, production_gains = production.lock_and_recalculate_resources(
        db, queue_entry.city_id
    )

    is_funded_wonder = (
        queue_entry.building_type == "world_wonder"
        and db.get(models.World, city.world_id).wonder_rules_version == balance.WONDER_ALLIANCE_RULES
    )
    if is_funded_wonder:
        wonder_funding.restore_cancelled_project(db, city, queue_entry.target_level)
        paid_cost = {}  # escrow remains ready; never leak liquidity on cancellation
    else:
        paid_cost = queue_entry.paid_cost or calculate_upgrade_cost(
            queue_entry.building_type, queue_entry.target_level,
        )
    refund = {
        resource: float(amount) * REFUND_FACTOR
        for resource, amount in paid_cost.items()
    }

    storage_limit = production.get_storage_limit(city)
    for resource, amount in refund.items():
        current_value = float(getattr(city, resource))
        if current_value >= storage_limit:
            continue
        setattr(city, resource, min(current_value + amount, storage_limit))

    db.delete(queue_entry)
    db.commit()
    production.record_resource_gains(db, city, production_gains)
    logger.info(
        "building_upgrade_cancelled",
        extra={
            "city_id": city.id,
            "building": queue_entry.building_type,
            "target_level": queue_entry.target_level,
            "refund": refund,
        },
    )
    return True
