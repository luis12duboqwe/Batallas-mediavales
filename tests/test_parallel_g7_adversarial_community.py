from datetime import datetime, timedelta, timezone
import threading
import time

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app import models, schemas
from app.database import SessionLocal, engine
from app.services import alliance as alliance_service
from app.services import community as community_service
from app.services import diplomacy
from app.services import hero as hero_service
from app.services import world_lifecycle


def _joined(db_session, user, world):
    db_session.add(models.PlayerWorld(user_id=user.id, world_id=world.id))


def _alliance(db_session, world, leader, *members):
    alliance = models.Alliance(
        name=f"G7 adversarial alliance {leader.id}",
        world_id=world.id,
        leader_id=leader.id,
        diplomacy="neutral",
    )
    db_session.add(alliance)
    db_session.flush()
    db_session.add(
        models.AllianceMember(
            alliance_id=alliance.id,
            user_id=leader.id,
            rank=3,
        )
    )
    for member in members:
        db_session.add(
            models.AllianceMember(
                alliance_id=alliance.id,
                user_id=member.id,
                rank=1,
            )
        )
    db_session.commit()
    db_session.refresh(alliance)
    return alliance


def test_diplomacy_cannot_be_cancelled_after_world_is_paused(db_session):
    world = db_session.query(models.World).first()
    alliance_a = models.Alliance(name="G7 cancel A", world_id=world.id)
    alliance_b = models.Alliance(name="G7 cancel B", world_id=world.id)
    db_session.add_all([alliance_a, alliance_b])
    db_session.commit()
    relation = diplomacy.request_relation(
        db_session,
        alliance_a.id,
        alliance_b.id,
        "ally",
    )
    relation = diplomacy.accept_relation(db_session, alliance_b.id, relation.id)

    world.lifecycle_status = "paused"
    world.is_active = False
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        diplomacy.cancel_relation(db_session, alliance_a.id, relation.id)

    assert exc.value.status_code == 409
    assert db_session.query(models.Diplomacy).filter_by(id=relation.id).one().status == "ally"


@pytest.mark.parametrize("operation", ["request", "accept", "cancel"])
@pytest.mark.parametrize("actor_rank", [schemas.RANK_MEMBER, 4])
def test_diplomacy_revalidates_actor_capability_after_pair_lock(
    db_session,
    user,
    operation,
    actor_rank,
):
    world = db_session.query(models.World).first()
    actor = models.User(
        username=f"g7_diplomacy_actor_{operation}",
        email=f"g7-diplomacy-actor-{operation}@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    target_leader = models.User(
        username=f"g7_diplomacy_target_{operation}",
        email=f"g7-diplomacy-target-{operation}@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add_all([actor, target_leader])
    db_session.commit()
    source = _alliance(db_session, world, user, actor)
    target = _alliance(db_session, world, target_leader, actor)
    (
        db_session.query(models.AllianceMember)
        .filter(models.AllianceMember.user_id == actor.id)
        .update({models.AllianceMember.rank: actor_rank})
    )
    db_session.commit()
    relation = diplomacy.request_relation(
        db_session,
        source.id,
        target.id,
        "nap",
    )

    with pytest.raises(HTTPException) as exc:
        if operation == "request":
            diplomacy.request_relation(
                db_session,
                source.id,
                target.id,
                "ally",
                actor_user_id=actor.id,
            )
        elif operation == "accept":
            diplomacy.accept_relation(
                db_session,
                target.id,
                relation.id,
                actor_user_id=actor.id,
            )
        else:
            diplomacy.cancel_relation(
                db_session,
                source.id,
                relation.id,
                actor_user_id=actor.id,
            )

    assert exc.value.status_code == 403
    assert (
        db_session.query(models.Diplomacy).filter_by(id=relation.id).one().status
        == "pending_nap"
    )


def test_alliance_invitation_is_rejected_when_world_is_paused(db_session, user):
    world = db_session.query(models.World).first()
    target = models.User(
        username="g7_paused_invitation_target",
        email="g7-paused-invitation-target@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(target)
    db_session.flush()
    _joined(db_session, user, world)
    _joined(db_session, target, world)
    alliance = _alliance(db_session, world, user)
    world.lifecycle_status = "paused"
    world.is_active = False
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        alliance_service.invite_member(db_session, alliance.id, user, target.id)

    assert exc.value.status_code == 409
    assert db_session.query(models.AllianceInvitation).count() == 0


def test_processed_invitation_conflict_is_a_domain_error_without_partial_write(
    db_session,
    user,
):
    world = db_session.query(models.World).first()
    target = models.User(
        username="g7_processed_invitation_target",
        email="g7-processed-invitation-target@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(target)
    db_session.flush()
    _joined(db_session, user, world)
    _joined(db_session, target, world)
    alliance = _alliance(db_session, world, user)
    invitation = models.AllianceInvitation(
        alliance_id=alliance.id,
        invited_user_id=target.id,
        invited_by_id=user.id,
        status="accepted",
    )
    db_session.add(invitation)
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        alliance_service.invite_member(db_session, alliance.id, user, target.id)

    assert exc.value.status_code == 400
    assert (
        db_session.query(models.AllianceInvitation)
        .filter_by(alliance_id=alliance.id, invited_user_id=target.id)
        .count()
        == 1
    )


def test_alliance_mass_message_is_rejected_when_world_is_paused(db_session, user):
    world = db_session.query(models.World).first()
    member = models.User(
        username="g7_paused_mass_message_member",
        email="g7-paused-mass-message-member@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(member)
    db_session.flush()
    _joined(db_session, user, world)
    _joined(db_session, member, world)
    alliance = _alliance(db_session, world, user, member)
    world.lifecycle_status = "paused"
    world.is_active = False
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        alliance_service.send_mass_message(
            db_session,
            alliance.id,
            user,
            "G7 paused",
            "This should not be delivered",
        )

    assert exc.value.status_code == 409
    assert db_session.query(models.Message).count() == 0


def test_transfer_leadership_is_rejected_when_world_is_paused(db_session, user):
    from app.services import community as community_service

    world = db_session.query(models.World).first()
    target_user = models.User(
        username="g7_paused_transfer_target",
        email="g7-paused-transfer-target@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(target_user)
    db_session.flush()
    alliance = _alliance(db_session, world, user, target_user)
    target = (
        db_session.query(models.AllianceMember)
        .filter_by(alliance_id=alliance.id, user_id=target_user.id)
        .one()
    )
    world.lifecycle_status = "paused"
    world.is_active = False
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        community_service.transfer_leadership(
            db_session,
            alliance.id,
            user.id,
            target.id,
        )

    assert exc.value.status_code == 409
    db_session.refresh(alliance)
    assert alliance.leader_id == user.id


@pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="Row-lock ordering requires PostgreSQL",
)
def test_alliance_creation_locks_world_before_founder_user(db_session, user):
    from sqlalchemy import event

    from app import schemas
    from app.services import community as community_service

    world = db_session.query(models.World).first()
    _joined(db_session, user, world)
    db_session.commit()
    statements = []

    def observe_locks(connection, cursor, statement, parameters, context, executemany):
        lowered = statement.lower()
        if any(lock in lowered for lock in ("for update", "for no key update")) and (
            "worlds" in lowered or "users" in lowered
        ):
            statements.append(lowered)

    event.listen(engine, "before_cursor_execute", observe_locks)
    try:
        community_service.create_alliance_serialized(
            db_session,
            schemas.AllianceCreate(
                name="G7 lock order alliance",
                world_id=world.id,
            ),
            user,
        )
    finally:
        event.remove(engine, "before_cursor_execute", observe_locks)

    world_lock_index = next(
        index for index, statement in enumerate(statements) if "worlds" in statement
    )
    founder_lock_index = next(
        index for index, statement in enumerate(statements) if "users" in statement
    )
    assert world_lock_index < founder_lock_index
    assert "for no key update" in statements[founder_lock_index]


def test_mass_message_normalizes_respects_inbox_limits_and_ignores_private_blocks(
    db_session,
    user,
):
    from app.services import social_privacy

    world = db_session.query(models.World).first()
    peer = models.User(
        username="g7_mass_message_peer",
        email="g7-mass-message-peer@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    base_peer = models.User(
        username="g7_mass_message_base_peer",
        email="g7-mass-message-base-peer@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add_all([peer, base_peer])
    db_session.flush()
    alliance = _alliance(db_session, world, user, peer, base_peer)
    db_session.add_all(
        [
            models.Message(
                sender_id=user.id,
                receiver_id=peer.id,
                world_id=world.id,
                subject=f"Mass inbox {index}",
                content="Existing",
                timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc)
                + timedelta(days=index),
            )
            for index in range(50)
        ]
        + [
            models.Message(
                sender_id=user.id,
                receiver_id=base_peer.id,
                world_id=world.id,
                subject=f"Base inbox {index}",
                content="Existing",
                timestamp=datetime(2021, 1, 1, tzinfo=timezone.utc)
                + timedelta(days=index),
            )
            for index in range(52)
        ]
    )
    db_session.add(
        models.PremiumStatus(user_id=peer.id, increased_message_storage=True)
    )
    db_session.add(
        models.UserBlock(
            blocker_id=peer.id,
            blocked_id=user.id,
            world_id=world.id,
        )
    )
    db_session.commit()
    oldest_id = (
        db_session.query(models.Message.id)
        .filter_by(receiver_id=peer.id, world_id=world.id)
        .order_by(models.Message.timestamp.asc(), models.Message.id.asc())
        .first()[0]
    )
    oldest_base_id = (
        db_session.query(models.Message.id)
        .filter_by(receiver_id=base_peer.id, world_id=world.id)
        .order_by(models.Message.timestamp.asc(), models.Message.id.asc())
        .first()[0]
    )

    result = alliance_service.send_mass_message(
        db_session,
        alliance.id,
        user,
        "  Council  ",
        "  Alliance-wide notice  ",
    )

    assert result == {"count": 3}
    peer_inbox = (
        db_session.query(models.Message)
        .filter_by(receiver_id=peer.id, world_id=world.id)
        .all()
    )
    assert len(peer_inbox) == 51
    assert oldest_id in {message.id for message in peer_inbox}
    assert any(
        message.subject == "[ALLIANCE] Council"
        and message.content == "Alliance-wide notice"
        for message in peer_inbox
    )
    assert social_privacy.interaction_blocked(db_session, user.id, peer.id, world.id)
    base_inbox = (
        db_session.query(models.Message)
        .filter_by(receiver_id=base_peer.id, world_id=world.id)
        .all()
    )
    assert len(base_inbox) == 50
    assert oldest_base_id not in {message.id for message in base_inbox}


def test_mass_message_rejects_whitespace_without_side_effects(db_session, user):
    world = db_session.query(models.World).first()
    alliance = _alliance(db_session, world, user)

    with pytest.raises(HTTPException) as exc:
        alliance_service.send_mass_message(
            db_session,
            alliance.id,
            user,
            "   ",
            "Content",
        )

    assert exc.value.status_code == 400
    assert db_session.query(models.Message).count() == 0
    assert db_session.query(models.Notification).count() == 0


@pytest.mark.parametrize(
    ("subject", "content"),
    [("   ", "Valid content"), ("Valid subject", "   ")],
)
def test_invalid_private_message_does_not_evict_existing_inbox_message(
    db_session,
    user,
    subject,
    content,
):
    from app import schemas
    from app.routers import message as message_router

    world = db_session.query(models.World).first()
    receiver = models.User(
        username="g7_message_receiver",
        email="g7-message-receiver@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(receiver)
    db_session.flush()
    _joined(db_session, user, world)
    _joined(db_session, receiver, world)
    user.world_id = world.id
    db_session.commit()
    oldest = models.Message(
        sender_id=user.id,
        receiver_id=receiver.id,
        world_id=world.id,
        subject="Keep this",
        content="Existing inbox message",
        timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc),
    )
    db_session.add(oldest)
    db_session.flush()
    db_session.add_all(
        [
            models.Message(
                sender_id=user.id,
                receiver_id=receiver.id,
                world_id=world.id,
                subject=f"Existing {index}",
                content="Existing inbox message",
            )
            for index in range(49)
        ]
    )
    db_session.commit()
    oldest_id = oldest.id

    with pytest.raises(HTTPException) as exc:
        message_router.send_message(
            schemas.MessageCreate(
                receiver_id=receiver.id,
                subject=subject,
                content=content,
            ),
            db_session,
            user,
        )

    assert exc.value.status_code == 400
    assert db_session.query(models.Message).filter_by(id=oldest_id).one_or_none() is not None
    assert db_session.query(models.Message).filter_by(receiver_id=receiver.id).count() == 50
    assert (
        db_session.query(models.PremiumStatus)
        .filter(models.PremiumStatus.user_id.in_((user.id, receiver.id)))
        .count()
        == 0
    )
    assert db_session.query(models.Notification).count() == 0


def test_valid_full_inbox_send_evicts_oldest_only_for_selected_world_and_recipient(
    db_session,
    user,
):
    from app import schemas
    from app.routers import message as message_router

    first_world = db_session.query(models.World).first()
    second_world = models.World(name="G7 full inbox second world")
    other_receiver = models.User(
        username="g7_other_receiver",
        email="g7-other-receiver@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    receiver = models.User(
        username="g7_full_inbox_receiver",
        email="g7-full-inbox-receiver@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add_all([second_world, other_receiver, receiver])
    db_session.flush()
    for member in (user, receiver, other_receiver):
        _joined(db_session, member, first_world)
    for member in (user, receiver, other_receiver):
        _joined(db_session, member, second_world)
    user.world_id = second_world.id
    db_session.commit()

    first_world_messages = [
        models.Message(
            sender_id=user.id,
            receiver_id=receiver.id,
            world_id=first_world.id,
            subject=f"First world {index}",
            content="Keep in the other world",
            timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc)
            + timedelta(days=index),
        )
        for index in range(50)
    ]
    second_world_messages = [
        models.Message(
            sender_id=user.id,
            receiver_id=receiver.id,
            world_id=second_world.id,
            subject=f"Second world {index}",
            content="Second world inbox",
            timestamp=datetime(2021, 1, 1, tzinfo=timezone.utc)
            + timedelta(days=index),
        )
        for index in range(52)
    ]
    other_recipient_message = models.Message(
        sender_id=user.id,
        receiver_id=other_receiver.id,
        world_id=second_world.id,
        subject="Other recipient",
        content="Do not evict",
    )
    db_session.add_all([*first_world_messages, *second_world_messages, other_recipient_message])
    db_session.commit()
    first_world_ids = {row.id for row in first_world_messages}
    second_world_oldest_id = second_world_messages[0].id
    other_recipient_id = other_recipient_message.id

    sent = message_router.send_message(
        schemas.MessageCreate(
            receiver_id=receiver.id,
            subject="  Replacement  ",
            content="  Valid replacement  ",
        ),
        db_session,
        user,
    )

    assert sent.world_id == second_world.id
    assert sent.subject == "Replacement"
    assert sent.content == "Valid replacement"
    assert {
        row.id
        for row in db_session.query(models.Message)
        .filter_by(receiver_id=receiver.id, world_id=first_world.id)
        .all()
    } == first_world_ids
    second_world_inbox = (
        db_session.query(models.Message)
        .filter_by(receiver_id=receiver.id, world_id=second_world.id)
        .all()
    )
    assert len(second_world_inbox) == 50
    assert second_world_oldest_id not in {row.id for row in second_world_inbox}
    assert sent.id in {row.id for row in second_world_inbox}
    assert (
        db_session.query(models.Message)
        .filter_by(id=other_recipient_id)
        .one_or_none()
        is not None
    )


def test_failed_message_notification_rolls_back_inbox_eviction_and_insert(
    db_session,
    user,
    monkeypatch,
):
    from app import schemas
    from app.routers import message as message_router

    world = db_session.query(models.World).first()
    receiver = models.User(
        username="g7_rollback_receiver",
        email="g7-rollback-receiver@example.com",
        hashed_password="placeholder",
        is_verified=True,
        world_id=world.id,
    )
    db_session.add(receiver)
    db_session.flush()
    user.world_id = world.id
    _joined(db_session, user, world)
    _joined(db_session, receiver, world)
    db_session.add_all(
        [
            models.Message(
                sender_id=user.id,
                receiver_id=receiver.id,
                world_id=world.id,
                subject=f"Rollback {index}",
                content="Existing",
                timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc)
                + timedelta(days=index),
            )
            for index in range(50)
        ]
    )
    db_session.commit()
    oldest_id = (
        db_session.query(models.Message.id)
        .filter_by(receiver_id=receiver.id, world_id=world.id)
        .order_by(models.Message.timestamp.asc(), models.Message.id.asc())
        .first()[0]
    )

    def fail_commit():
        raise RuntimeError("notification persistence failed")

    monkeypatch.setattr(db_session, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="notification persistence failed"):
        message_router.send_message(
            schemas.MessageCreate(
                receiver_id=receiver.id,
                subject="Atomic replacement",
                content="New message",
            ),
            db_session,
            user,
        )

    db_session.expire_all()
    assert (
        db_session.query(models.Message)
        .filter_by(id=oldest_id)
        .one_or_none()
        is not None
    )
    assert (
        db_session.query(models.Message)
        .filter_by(receiver_id=receiver.id, world_id=world.id)
        .count()
        == 50
    )
    assert db_session.query(models.Notification).count() == 0


def test_notification_dispatch_failure_does_not_turn_committed_send_into_error(
    db_session,
    user,
    monkeypatch,
):
    from app import schemas
    from app.routers import message as message_router

    world = db_session.query(models.World).first()
    receiver = models.User(
        username="g7_dispatch_failure_receiver",
        email="g7-dispatch-failure-receiver@example.com",
        hashed_password="placeholder",
        is_verified=True,
        world_id=world.id,
    )
    db_session.add(receiver)
    db_session.flush()
    user.world_id = world.id
    _joined(db_session, user, world)
    _joined(db_session, receiver, world)
    db_session.commit()

    async def fail_notification(*args, **kwargs):
        raise RuntimeError("socket unavailable")

    monkeypatch.setattr(
        message_router.socket_manager,
        "notify_user",
        fail_notification,
    )
    sent = message_router.send_message(
        schemas.MessageCreate(
            receiver_id=receiver.id,
            subject="Committed delivery",
            content="Realtime is best effort",
        ),
        db_session,
        user,
    )

    assert sent.subject == "Committed delivery"
    assert db_session.query(models.Message).filter_by(id=sent.id).one()
    assert (
        db_session.query(models.Notification)
        .filter_by(user_id=receiver.id, type="message_received")
        .count()
        == 1
    )


def test_private_websocket_revalidates_recipient_world_and_privacy_per_send(
    client,
    db_session,
    user,
):
    from app.routers.auth import create_access_token

    world = db_session.query(models.World).first()
    receiver = models.User(
        username="g7_socket_private_receiver",
        email="g7-socket-private-receiver@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(receiver)
    db_session.flush()
    user.world_id = world.id
    _joined(db_session, user, world)
    _joined(db_session, receiver, world)
    db_session.commit()
    token = create_access_token(
        {"sub": user.username, "type": "access", "ver": user.auth_version}
    )

    with client.websocket_connect(
        f"/chat/private?token={token}&receiver_id={receiver.id}"
    ) as socket:
        db_session.query(models.PlayerWorld).filter_by(
            user_id=receiver.id,
            world_id=world.id,
        ).delete()
        db_session.commit()
        socket.send_json({"content": "not delivered across worlds"})
        assert socket.receive_json()["error"] == "Private interaction blocked"

    assert db_session.query(models.ChatMessage).count() == 0


def test_existing_websocket_rejects_paused_world_and_resumes_after_reopen(
    client,
    db_session,
    user,
    monkeypatch,
):
    from app.routers.auth import create_access_token
    from app.services.chat_manager import chat_manager

    world = db_session.query(models.World).first()
    world.is_active = True
    world.lifecycle_status = "open"
    user.world_id = world.id
    _joined(db_session, user, world)
    db_session.commit()
    token = create_access_token(
        {"sub": user.username, "type": "access", "ver": user.auth_version}
    )
    chat_manager.last_message_at.pop(user.id, None)
    original_broadcast = chat_manager.broadcast

    async def assert_transaction_closed(*args, **kwargs):
        assert not db_session.in_transaction(), "socket opened a DB transaction before awaiting broadcast"
        return await original_broadcast(*args, **kwargs)

    monkeypatch.setattr(chat_manager, "broadcast", assert_transaction_closed)

    with client.websocket_connect(f"/chat/global?token={token}") as socket:
        world.lifecycle_status = "paused"
        world.is_active = False
        db_session.commit()
        socket.send_json({"content": "blocked while paused"})
        assert socket.receive_json()["error"] == "World is not open"
        assert db_session.query(models.ChatMessage).count() == 0

        world.lifecycle_status = "open"
        world.is_active = True
        db_session.commit()
        socket.send_json({"content": "accepted after reopen"})
        assert socket.receive_json()["content"] == "accepted after reopen"

    messages = db_session.query(models.ChatMessage).all()
    assert len(messages) == 1
    assert messages[0].content == "accepted after reopen"


@pytest.mark.parametrize("lifecycle_status", ["closed", "archived"])
def test_existing_websocket_cannot_write_closed_or_archived_world(
    client,
    db_session,
    user,
    lifecycle_status,
):
    from app.routers.auth import create_access_token

    world = db_session.query(models.World).first()
    world.is_active = True
    world.lifecycle_status = "open"
    user.world_id = world.id
    _joined(db_session, user, world)
    db_session.commit()
    token = create_access_token(
        {"sub": user.username, "type": "access", "ver": user.auth_version}
    )

    with client.websocket_connect(f"/chat/global?token={token}") as socket:
        world.lifecycle_status = lifecycle_status
        world.is_active = False
        db_session.commit()
        socket.send_json({"content": "not written"})
        assert socket.receive_json()["error"] == "World is not open"

    assert db_session.query(models.ChatMessage).count() == 0


@pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="World lifecycle row-lock validation requires PostgreSQL",
)
def test_pause_serializes_with_leadership_transfer_and_rejects_after_pause(
    db_session,
    user,
):
    from app.services import community as community_service

    world = db_session.query(models.World).first()
    target_user = models.User(
        username="g7_transfer_pause_target",
        email="g7-transfer-pause-target@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(target_user)
    db_session.flush()
    alliance = _alliance(db_session, world, user, target_user)
    target = (
        db_session.query(models.AllianceMember)
        .filter_by(alliance_id=alliance.id, user_id=target_user.id)
        .one()
    )
    world_lifecycle.require_world_open(db_session, world.id, lock=True)

    gate_query_started = threading.Event()
    results = []

    def observe_gate_query(connection, cursor, statement, parameters, context, executemany):
        if (
            threading.current_thread().name == "g7-transfer-writer"
            and "worlds" in statement.lower()
            and "for update" in statement.lower()
        ):
            gate_query_started.set()

    from sqlalchemy import event

    event.listen(engine, "before_cursor_execute", observe_gate_query)

    def transfer_after_pause_gate():
        session = SessionLocal()
        try:
            community_service.transfer_leadership(
                session,
                alliance.id,
                user.id,
                target.id,
            )
            results.append("transferred")
        except HTTPException as exc:
            session.rollback()
            results.append(exc.status_code)
        finally:
            session.close()

    writer = threading.Thread(target=transfer_after_pause_gate, name="g7-transfer-writer")
    try:
        writer.start()
        assert gate_query_started.wait(timeout=5)
        db_session.refresh(world)
        world.lifecycle_status = "paused"
        world.is_active = False
        db_session.commit()
        writer.join(timeout=10)
        assert not writer.is_alive(), "Leadership transfer remained blocked after pause"
    finally:
        event.remove(engine, "before_cursor_execute", observe_gate_query)

    assert results == [409]
    db_session.refresh(alliance)
    assert alliance.leader_id == user.id


@pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="World lifecycle row-lock validation requires PostgreSQL",
)
def test_pause_serializes_with_invitation_and_rejects_after_pause(db_session, user):
    world = db_session.query(models.World).first()
    target = models.User(
        username="g7_pause_race_target",
        email="g7-pause-race-target@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(target)
    db_session.flush()
    _joined(db_session, user, world)
    _joined(db_session, target, world)
    alliance = _alliance(db_session, world, user)
    world_lifecycle.require_world_open(db_session, world.id, lock=True)

    gate_query_started = threading.Event()
    results = []

    def observe_gate_query(connection, cursor, statement, parameters, context, executemany):
        if (
            threading.current_thread().name == "g7-invitation-writer"
            and "worlds" in statement.lower()
            and "for update" in statement.lower()
        ):
            gate_query_started.set()

    from sqlalchemy import event

    event.listen(engine, "before_cursor_execute", observe_gate_query)

    def invite_after_pause_gate():
        session = SessionLocal()
        try:
            actor = session.query(models.User).filter_by(id=user.id).one()
            alliance_service.invite_member(session, alliance.id, actor, target.id)
            results.append("created")
        except HTTPException as exc:
            session.rollback()
            results.append(exc.status_code)
        finally:
            session.close()

    writer = threading.Thread(target=invite_after_pause_gate, name="g7-invitation-writer")
    try:
        writer.start()
        assert gate_query_started.wait(timeout=5)
        db_session.refresh(world)
        world.lifecycle_status = "paused"
        world.is_active = False
        db_session.commit()
        writer.join(timeout=10)
        assert not writer.is_alive(), "Invitation writer remained blocked after pause"
    finally:
        event.remove(engine, "before_cursor_execute", observe_gate_query)

    assert results == [409]
    assert db_session.query(models.AllianceInvitation).count() == 0


@pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="World lifecycle row-lock validation requires PostgreSQL",
)
def test_rejected_send_after_pause_does_not_create_premium_status(db_session, user):
    from app import schemas
    from app.routers import message as message_router

    world = db_session.query(models.World).first()
    receiver = models.User(
        username="g7_premium_pause_receiver",
        email="g7-premium-pause-receiver@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(receiver)
    db_session.flush()
    user.world_id = world.id
    receiver.world_id = world.id
    _joined(db_session, user, world)
    _joined(db_session, receiver, world)
    db_session.commit()
    sender_id = user.id
    receiver_id = receiver.id
    world_lifecycle.require_world_open(db_session, world.id, lock=True)

    gate_query_started = threading.Event()
    results = []

    def observe_gate_query(connection, cursor, statement, parameters, context, executemany):
        if (
            threading.current_thread().name == "g7-message-writer"
            and "worlds" in statement.lower()
            and "for update" in statement.lower()
        ):
            gate_query_started.set()

    from sqlalchemy import event

    event.listen(engine, "before_cursor_execute", observe_gate_query)

    def send_after_pause_gate():
        session = SessionLocal()
        try:
            sender = session.query(models.User).filter_by(id=sender_id).one()
            message_router.send_message(
                schemas.MessageCreate(
                    receiver_id=receiver_id,
                    subject="Will not be persisted",
                    content="No premium rows should be created",
                ),
                session,
                sender,
            )
            results.append("sent")
        except HTTPException as exc:
            session.rollback()
            results.append(exc.status_code)
        finally:
            session.close()

    writer = threading.Thread(target=send_after_pause_gate, name="g7-message-writer")
    try:
        writer.start()
        assert gate_query_started.wait(timeout=5)
        db_session.refresh(world)
        world.lifecycle_status = "paused"
        world.is_active = False
        db_session.commit()
        writer.join(timeout=10)
        assert not writer.is_alive(), "Private-message writer remained blocked after pause"
    finally:
        event.remove(engine, "before_cursor_execute", observe_gate_query)

    assert results == [409]
    assert (
        db_session.query(models.PremiumStatus)
        .filter(models.PremiumStatus.user_id.in_((sender_id, receiver_id)))
        .count()
        == 0
    )
    assert db_session.query(models.Message).count() == 0
    assert db_session.query(models.Notification).count() == 0


@pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="Concurrent inbox serialization requires PostgreSQL row locks",
)
def test_concurrent_full_inbox_sends_keep_limit_and_both_deliveries(
    db_session,
    user,
):
    from app import schemas
    from app.routers import message as message_router

    world = db_session.query(models.World).first()
    sender_two = models.User(
        username="g7_concurrent_sender_two",
        email="g7-concurrent-sender-two@example.com",
        hashed_password="placeholder",
        is_verified=True,
        world_id=world.id,
    )
    receiver = models.User(
        username="g7_concurrent_receiver",
        email="g7-concurrent-receiver@example.com",
        hashed_password="placeholder",
        is_verified=True,
        world_id=world.id,
    )
    db_session.add_all([sender_two, receiver])
    db_session.flush()
    user.world_id = world.id
    for member in (user, sender_two, receiver):
        _joined(db_session, member, world)
    db_session.add_all(
        [
            models.Message(
                sender_id=user.id,
                receiver_id=receiver.id,
                world_id=world.id,
                subject=f"Concurrent inbox {index}",
                content="Existing",
                timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc)
                + timedelta(days=index),
            )
            for index in range(50)
        ]
    )
    db_session.commit()

    sender_ids = (user.id, sender_two.id)
    receiver_id = receiver.id
    start_barrier = threading.Barrier(2)
    successes = []
    errors = []
    result_lock = threading.Lock()

    def send(index):
        session = SessionLocal()
        try:
            sender = session.query(models.User).filter_by(id=sender_ids[index]).one()
            start_barrier.wait(timeout=5)
            message = message_router.send_message(
                schemas.MessageCreate(
                    receiver_id=receiver_id,
                    subject=f"Concurrent send {index}",
                    content="Valid concurrent content",
                ),
                session,
                sender,
            )
            with result_lock:
                successes.append(message.id)
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=send, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive(), "Concurrent inbox send did not finish"

    assert len(successes) == 2
    assert errors == []
    db_session.expire_all()
    inbox = (
        db_session.query(models.Message)
        .filter_by(receiver_id=receiver.id, world_id=world.id)
        .all()
    )
    assert len(inbox) == 50
    assert set(successes).issubset({row.id for row in inbox})


@pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="Concurrent invitation serialization requires PostgreSQL",
)
def test_concurrent_duplicate_invitations_return_one_domain_conflict(db_session, user):
    from sqlalchemy import event

    world = db_session.query(models.World).first()
    target = models.User(
        username="g7_duplicate_invitation_target",
        email="g7-duplicate-invitation-target@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(target)
    db_session.flush()
    _joined(db_session, user, world)
    _joined(db_session, target, world)
    alliance = _alliance(db_session, world, user)
    db_session.commit()

    start_barrier = threading.Barrier(2)
    successes = []
    errors = []
    result_lock = threading.Lock()
    participant_locks = []

    def observe_invitation_lock(connection, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if "users" in sql and ("for update" in sql or "for no key update" in sql):
            participant_locks.append(sql)

    def invite():
        session = SessionLocal()
        try:
            actor = session.query(models.User).filter_by(id=user.id).one()
            start_barrier.wait(timeout=5)
            alliance_service.invite_member(session, alliance.id, actor, target.id)
            with result_lock:
                successes.append(True)
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=invite) for _ in range(2)]
    event.listen(engine, "before_cursor_execute", observe_invitation_lock)
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive(), "Concurrent invitation did not finish"
    finally:
        event.remove(engine, "before_cursor_execute", observe_invitation_lock)

    assert len(successes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], HTTPException)
    assert errors[0].status_code == 400
    assert len(participant_locks) == 2
    assert all("for no key update" in statement for statement in participant_locks)
    assert (
        db_session.query(models.AllianceInvitation)
        .filter_by(alliance_id=alliance.id, invited_user_id=target.id)
        .count()
        == 1
    )


@pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="Invitation acceptance lock mode requires PostgreSQL",
)
def test_invitation_acceptance_uses_fk_compatible_user_lock(db_session, user):
    from sqlalchemy import event

    world = db_session.query(models.World).first()
    target = models.User(
        username="g7_acceptance_lock_target",
        email="g7-acceptance-lock-target@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(target)
    db_session.flush()
    _joined(db_session, user, world)
    _joined(db_session, target, world)
    alliance = _alliance(db_session, world, user)
    invitation = models.AllianceInvitation(
        alliance_id=alliance.id,
        invited_user_id=target.id,
        invited_by_id=user.id,
        status="pending",
    )
    db_session.add(invitation)
    db_session.commit()

    user_locks = []

    def observe_acceptance_lock(connection, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if "users" in sql and ("for update" in sql or "for no key update" in sql):
            user_locks.append(sql)

    event.listen(engine, "before_cursor_execute", observe_acceptance_lock)
    try:
        membership = alliance_service.accept_invitation(db_session, invitation.id, target)
    finally:
        event.remove(engine, "before_cursor_execute", observe_acceptance_lock)

    assert membership.user_id == target.id
    assert len(user_locks) == 1
    assert "for no key update" in user_locks[0]


@pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="Diplomacy/leadership lock ordering requires PostgreSQL",
)
@pytest.mark.parametrize("operation", ["request", "accept", "cancel"])
def test_diplomacy_world_lock_precedes_leadership_transfer(
    db_session,
    user,
    operation,
):
    from sqlalchemy import event

    world = db_session.query(models.World).first()
    transfer_target = models.User(
        username=f"g7_diplomacy_transfer_target_{operation}",
        email=f"g7-diplomacy-transfer-target-{operation}@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    other_leader = models.User(
        username=f"g7_diplomacy_other_leader_{operation}",
        email=f"g7-diplomacy-other-leader-{operation}@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add_all([transfer_target, other_leader])
    db_session.flush()
    source = _alliance(db_session, world, user, transfer_target)
    target_alliance = _alliance(db_session, world, other_leader)
    relation = None
    if operation in {"accept", "cancel"}:
        relation = diplomacy.request_relation(
            db_session,
            source.id,
            target_alliance.id,
            "ally",
        )
    db_session.commit()

    world_id = world.id
    source_id = source.id
    target_id = target_alliance.id
    transfer_target_member_id = (
        db_session.query(models.AllianceMember.id)
        .filter_by(alliance_id=source_id, user_id=transfer_target.id)
        .scalar()
    )
    relation_id = relation.id if relation is not None else None
    transfer_world_locked = threading.Event()
    diplomacy_waiting_for_world = threading.Event()
    release_transfer = threading.Event()
    results = []
    errors = []
    result_lock = threading.Lock()
    backend_pids = {}

    def observe_transfer_world_lock(
        connection,
        cursor,
        statement,
        parameters,
        context,
        executemany,
    ):
        if (
            threading.current_thread().name == "g7-leadership-transfer"
            and "worlds" in statement.lower()
            and "for update" in statement.lower()
        ):
            transfer_world_locked.set()
            if not release_transfer.wait(timeout=5):
                raise TimeoutError("test did not release leadership world lock")

    def observe_diplomacy_world_lock(
        connection,
        cursor,
        statement,
        parameters,
        context,
        executemany,
    ):
        if (
            threading.current_thread().name == "g7-diplomacy-writer"
            and "worlds" in statement.lower()
            and "for update" in statement.lower()
        ):
            diplomacy_waiting_for_world.set()

    def run_transfer():
        session = SessionLocal()
        try:
            backend_pids["transfer"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar_one()
            community_service.transfer_leadership(
                session,
                source_id,
                user.id,
                transfer_target_member_id,
            )
            with result_lock:
                results.append("transferred")
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()

    def run_diplomacy():
        session = SessionLocal()
        try:
            backend_pids["diplomacy"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar_one()
            if operation == "request":
                result = diplomacy.request_relation(
                    session,
                    source_id,
                    target_id,
                    "nap",
                    actor_user_id=user.id,
                )
            elif operation == "accept":
                result = diplomacy.accept_relation(
                    session,
                    target_id,
                    relation_id,
                    actor_user_id=other_leader.id,
                )
            else:
                result = diplomacy.cancel_relation(
                    session,
                    source_id,
                    relation_id,
                    actor_user_id=user.id,
                )
            with result_lock:
                results.append(
                    result.status if hasattr(result, "status") else result["detail"]
                )
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()

    event.listen(engine, "after_cursor_execute", observe_transfer_world_lock)
    event.listen(engine, "before_cursor_execute", observe_diplomacy_world_lock)
    transfer_thread = threading.Thread(
        target=run_transfer,
        name="g7-leadership-transfer",
    )
    diplomacy_thread = None
    try:
        transfer_thread.start()
        assert transfer_world_locked.wait(timeout=5), "transfer did not lock world first"
        diplomacy_thread = threading.Thread(
            target=run_diplomacy,
            name="g7-diplomacy-writer",
        )
        diplomacy_thread.start()
        assert diplomacy_waiting_for_world.wait(
            timeout=5
        ), "diplomacy did not request world lock first"
        deadline = time.monotonic() + 5
        with engine.connect() as observer:
            while True:
                waiting_on_transfer = observer.execute(
                    text(
                        """
                        SELECT wait_event_type = 'Lock'
                            AND :transfer_pid = ANY(pg_blocking_pids(pid))
                        FROM pg_stat_activity
                        WHERE pid = :diplomacy_pid
                          AND query ILIKE '%worlds%'
                        """
                    ),
                    {
                        "diplomacy_pid": backend_pids["diplomacy"],
                        "transfer_pid": backend_pids["transfer"],
                    },
                ).scalar_one_or_none()
                if waiting_on_transfer:
                    break
                assert time.monotonic() < deadline, (
                    "diplomacy was not observed blocked by the leadership world lock"
                )
    finally:
        release_transfer.set()
        transfer_thread.join(timeout=10)
        if diplomacy_thread is not None:
            diplomacy_thread.join(timeout=10)
        event.remove(engine, "after_cursor_execute", observe_transfer_world_lock)
        event.remove(engine, "before_cursor_execute", observe_diplomacy_world_lock)

    assert not transfer_thread.is_alive(), "Leadership transfer deadlocked"
    assert diplomacy_thread is not None
    assert not diplomacy_thread.is_alive(), "Diplomacy operation deadlocked"
    assert errors == []
    assert results[0] == "transferred"

    db_session.expire_all()
    db_session.refresh(source)
    assert source.leader_id == transfer_target.id
    relation_query = db_session.query(models.Diplomacy).filter(
        models.Diplomacy.alliance_a_id == source_id,
        models.Diplomacy.alliance_b_id == target_id,
    )
    if operation == "request":
        assert "pending_nap" in results
        assert relation_query.one().status == "pending_nap"
    elif operation == "accept":
        assert "ally" in results
        assert relation_query.one().status == "ally"
    else:
        assert "Relation cancelled" in results
        assert relation_query.one_or_none() is None


def test_http_alliance_chat_rechecks_membership_after_world_lock(db_session, user, monkeypatch):
    from app.services import community as community_service

    world = db_session.query(models.World).first()
    member = models.User(username="g7_chat_kicked", email="g7-chat-kicked@example.com",
                         hashed_password="placeholder", is_verified=True, world_id=world.id)
    db_session.add(member)
    db_session.flush()
    alliance = _alliance(db_session, world, user, member)
    original = world_lifecycle.require_world_open_http

    def gate_after_membership_removal(db, world_id, **kwargs):
        result = original(db, world_id, **kwargs)
        # Deterministic injection of the state visible after a concurrent kick.
        db.query(models.AllianceMember).filter_by(alliance_id=alliance.id, user_id=member.id).delete()
        db.flush()
        return result

    monkeypatch.setattr(world_lifecycle, "require_world_open_http", gate_after_membership_removal)
    with pytest.raises(HTTPException) as error:
        community_service.post_alliance_chat_message(db_session, alliance.id, member, "stale member")
    assert error.value.status_code == 403
    assert db_session.query(models.ChatMessage).count() == 0
    db_session.rollback()


@pytest.mark.parametrize("lifecycle", ["paused", "closed"])
def test_privacy_writes_remain_available_in_non_open_worlds(db_session, user, lifecycle):
    from app.services import social_privacy

    world = db_session.query(models.World).first()
    peer = models.User(username="g7_privacy_peer", email="g7-privacy-peer@example.com",
                       hashed_password="placeholder", is_verified=True)
    db_session.add(peer)
    db_session.flush()
    _joined(db_session, user, world)
    _joined(db_session, peer, world)
    world.lifecycle_status = lifecycle
    world.is_active = False
    db_session.commit()

    first = social_privacy.block_user(db_session, user.id, peer.id, world.id)
    assert social_privacy.block_user(db_session, user.id, peer.id, world.id).id == first.id
    assert social_privacy.interaction_blocked(db_session, peer.id, user.id, world.id)
    social_privacy.unblock_user(db_session, user.id, peer.id, world.id)
    social_privacy.unblock_user(db_session, user.id, peer.id, world.id)
    assert not social_privacy.interaction_blocked(db_session, user.id, peer.id, world.id)


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL row lock ordering")
@pytest.mark.parametrize("operation", ["block", "unblock"])
def test_privacy_world_lock_precedes_participants_during_message_send(db_session, user, operation):
    from sqlalchemy import event
    from app.services import social_privacy
    from app.routers import message as message_router

    world = db_session.query(models.World).first()
    peer = models.User(username="g7_privacy_lock_peer", email="g7-privacy-lock@example.com",
                       hashed_password="placeholder", is_verified=True, world_id=world.id)
    db_session.add(peer)
    db_session.flush()
    user.world_id = world.id
    _joined(db_session, user, world)
    _joined(db_session, peer, world)
    db_session.commit()
    sender_id, peer_id, world_id = user.id, peer.id, world.id
    if operation == "unblock":
        social_privacy.block_user(db_session, peer_id, sender_id, world_id)
    db_session.rollback()

    first_lock = threading.Event()
    lock_order = []
    errors = []
    results = []

    def observe(connection, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if threading.current_thread().name != "g7-privacy-writer" or not any(
            lock_clause in sql for lock_clause in ("for update", "for no key update")
        ):
            return
        if "worlds" in sql:
            lock_order.append("world")
        elif "users" in sql:
            lock_order.append("users")
        else:
            lock_order.append("other")
        first_lock.set()

    def privacy_write():
        session = SessionLocal()
        try:
            session.execute(text("SET LOCAL lock_timeout = '5s'"))
            method = getattr(social_privacy, operation + "_user")
            method(session, peer_id, sender_id, world_id)
            results.append("ok")
        except Exception as exc:
            errors.append(exc)
            session.rollback()
        finally:
            session.close()

    writer = threading.Thread(target=privacy_write, name="g7-privacy-writer")
    started = False
    event.listen(engine, "before_cursor_execute", observe)
    try:
        db_session.execute(text("SET LOCAL lock_timeout = '5s'"))
        world_lifecycle.require_world_open(db_session, world_id)
        writer.start()
        started = True
        assert first_lock.wait(5), "Privacy writer did not attempt a row lock"
        assert lock_order[0] == "world", "Privacy must not acquire user locks before world"
        sender = db_session.query(models.User).filter_by(id=sender_id).one()
        payload = schemas.MessageCreate(receiver_id=peer_id, subject="G7 privacy race",
                                        content="Valid private content")
        if operation == "block":
            delivered = message_router.send_message(payload, db_session, sender)
            assert delivered.id
        else:
            with pytest.raises(HTTPException) as exc:
                message_router.send_message(payload, db_session, sender)
            assert exc.value.status_code == 403
    finally:
        db_session.rollback()
        if started:
            writer.join(10)
        event.remove(engine, "before_cursor_execute", observe)

    assert not writer.is_alive(), "Privacy operation did not finish"
    assert errors == []
    assert results == ["ok"]
    assert lock_order[:2] == ["world", "users"]
    db_session.expire_all()
    assert social_privacy.interaction_blocked(db_session, sender_id, peer_id, world_id) == (operation == "block")


@pytest.mark.parametrize("lifecycle_status", ["paused", "closed", "archived"])
def test_hero_lazy_read_remains_available_across_world_lifecycle(
    db_session,
    user,
    lifecycle_status,
):
    world = db_session.query(models.World).first()
    city = models.City(
        name=f"G7 hero lifecycle city {lifecycle_status}",
        owner_id=user.id,
        world_id=world.id,
        x=61,
        y=61,
    )
    db_session.add(city)
    world.lifecycle_status = lifecycle_status
    world.is_active = False
    db_session.commit()

    hero = hero_service.get_hero(db_session, user.id, world.id)
    assert hero.world_id == world.id
    assert hero.city_id == city.id
    assert hero_service.get_hero(db_session, user.id, world.id).id == hero.id


def test_hero_lazy_creation_without_owned_city_fails_without_partial_row(
    db_session,
    user,
):
    world = db_session.query(models.World).first()

    with pytest.raises(ValueError, match="Hero requires an owned city"):
        hero_service.get_hero(db_session, user.id, world.id)

    assert (
        db_session.query(models.Hero)
        .filter_by(user_id=user.id, world_id=world.id)
        .count()
        == 0
    )


@pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="Hero/social lock ordering requires PostgreSQL row locks",
)
@pytest.mark.parametrize("writer_kind", ["private_message", "private_websocket"])
def test_hero_lazy_creation_waits_for_world_before_social_user_locks(
    db_session,
    user,
    client,
    writer_kind,
):
    from sqlalchemy import event

    from app.routers import message as message_router
    from app.routers.auth import create_access_token
    from app.services.chat_manager import chat_manager

    world = db_session.query(models.World).first()
    receiver = models.User(
        username=f"g7_hero_social_receiver_{writer_kind}",
        email=f"g7-hero-social-receiver-{writer_kind}@example.com",
        hashed_password="placeholder",
        is_verified=True,
    )
    db_session.add(receiver)
    db_session.flush()
    user.world_id = world.id
    _joined(db_session, user, world)
    _joined(db_session, receiver, world)
    city = models.City(
        name=f"G7 hero social city {writer_kind}",
        owner_id=user.id,
        world_id=world.id,
        x=60,
        y=60,
    )
    db_session.add(city)
    db_session.commit()
    assert (
        db_session.query(models.Hero)
        .filter_by(user_id=user.id, world_id=world.id)
        .one_or_none()
        is None
    )

    world_lock_held = threading.Event()
    release_writer = threading.Event()
    hero_started = threading.Event()
    hero_done = threading.Event()
    websocket_ready = threading.Event()
    send_websocket = threading.Event()
    backend_pids = {}
    outcomes = []
    errors = []
    result_lock = threading.Lock()

    def set_bounded_lock_timeout(
        connection,
        cursor,
        statement,
        parameters,
        context,
        executemany,
    ):
        sql = statement.lower()
        if "worlds" in sql and "for update" in sql:
            cursor.execute("SET LOCAL lock_timeout = '10s'")

    def pause_after_social_world_lock(
        connection,
        cursor,
        statement,
        parameters,
        context,
        executemany,
    ):
        sql = statement.lower()
        if "worlds" not in sql or "for update" not in sql or "lifecycle_status" not in sql:
            return
        backend_pids["writer"] = connection.connection.driver_connection.info.backend_pid
        world_lock_held.set()
        if not release_writer.wait(timeout=10):
            raise TimeoutError("test did not release social world lock")

    def create_hero():
        session = SessionLocal()
        try:
            backend_pids["hero"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar_one()
            hero_started.set()
            created = hero_service.get_hero(session, user.id, world.id)
            with result_lock:
                outcomes.append(("hero", created.id))
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()
            hero_done.set()

    def send_private_message():
        session = SessionLocal()
        try:
            sender = session.query(models.User).filter_by(id=user.id).one()
            sent = message_router.send_message(
                schemas.MessageCreate(
                    receiver_id=receiver.id,
                    subject="G7 hero lock ordering",
                    content="Private message completes after hero waits for world",
                ),
                session,
                sender,
            )
            with result_lock:
                outcomes.append(("private_message", sent.id))
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()

    token = create_access_token(
        {"sub": user.username, "type": "access", "ver": user.auth_version}
    )

    def send_private_websocket():
        try:
            with client.websocket_connect(
                f"/chat/private?token={token}&receiver_id={receiver.id}"
            ) as socket:
                websocket_ready.set()
                if not send_websocket.wait(timeout=10):
                    raise TimeoutError("test did not trigger private WebSocket send")
                socket.send_json({"content": "Private WebSocket after hero lock wait"})
                response = socket.receive_json()
                with result_lock:
                    outcomes.append(("private_websocket", response.get("id")))
        except Exception as exc:
            with result_lock:
                errors.append(exc)

    chat_manager.last_message_at.pop(user.id, None)
    writer_thread = None
    hero_thread = threading.Thread(target=create_hero, name="g7-hero-creator")
    event.listen(engine, "before_cursor_execute", set_bounded_lock_timeout)
    event.listen(engine, "after_cursor_execute", pause_after_social_world_lock)
    try:
        if writer_kind == "private_message":
            writer_thread = threading.Thread(
                target=send_private_message,
                name="g7-private-message-writer",
            )
            writer_thread.start()
        else:
            writer_thread = threading.Thread(
                target=send_private_websocket,
                name="g7-private-websocket-writer",
            )
            writer_thread.start()
            assert websocket_ready.wait(timeout=5), "private WebSocket did not connect"
            send_websocket.set()

        assert world_lock_held.wait(timeout=5), "social send did not lock its world"
        hero_thread.start()
        assert hero_started.wait(timeout=5), "hero creation did not start"

        deadline = time.monotonic() + 5
        with engine.connect() as observer:
            while True:
                blocked_by_writer = observer.execute(
                    text(
                        """
                        SELECT wait_event_type = 'Lock'
                            AND :writer_pid = ANY(pg_blocking_pids(pid))
                        FROM pg_stat_activity
                        WHERE pid = :hero_pid
                        """
                    ),
                    {
                        "hero_pid": backend_pids["hero"],
                        "writer_pid": backend_pids["writer"],
                    },
                ).scalar_one_or_none()
                if blocked_by_writer:
                    break
                assert not hero_done.is_set(), (
                    "hero creation completed without waiting for the world lock"
                )
                assert time.monotonic() < deadline, (
                    "PostgreSQL did not show hero creation blocked by the social writer"
                )
        release_writer.set()
        if writer_kind == "private_websocket":
            assert not errors, f"WebSocket write failed: {errors!r}"
    finally:
        release_writer.set()
        send_websocket.set()
        if writer_thread is not None:
            writer_thread.join(timeout=15)
        if hero_thread.ident is not None:
            hero_thread.join(timeout=15)
        event.remove(engine, "before_cursor_execute", set_bounded_lock_timeout)
        event.remove(engine, "after_cursor_execute", pause_after_social_world_lock)

    assert writer_thread is not None and not writer_thread.is_alive()
    assert hero_thread.ident is not None and not hero_thread.is_alive()
    assert errors == []
    assert {kind for kind, _ in outcomes} == {"hero", writer_kind}

    hero_row = (
        db_session.query(models.Hero)
        .filter_by(user_id=user.id, world_id=world.id)
        .one()
    )
    assert ("hero", hero_row.id) in outcomes
    if writer_kind == "private_message":
        assert db_session.query(models.Message).filter_by(
            sender_id=user.id,
            receiver_id=receiver.id,
            world_id=world.id,
        ).count() == 1
    else:
        assert db_session.query(models.ChatMessage).filter_by(
            user_id=user.id,
            receiver_id=receiver.id,
            world_id=world.id,
            channel="private",
        ).count() == 1


def _admin_social_pair(db_session, world, ordering, suffix):
    def create_user(name, *, is_admin=False):
        created = models.User(
            username=f"g7_freeze_{name}_{suffix}",
            email=f"g7-freeze-{name}-{suffix}@example.com",
            hashed_password="placeholder",
            is_verified=True,
            is_admin=is_admin,
            world_id=world.id,
        )
        db_session.add(created)
        db_session.flush()
        return created

    if ordering == "admin_first":
        admin = create_user("admin", is_admin=True)
        target = create_user("target")
    else:
        target = create_user("target")
        admin = create_user("admin", is_admin=True)
    _joined(db_session, admin, world)
    _joined(db_session, target, world)
    db_session.commit()
    return admin, target


def _wait_for_backend_block(blocker_pid, waiting_pid, completed):
    deadline = time.monotonic() + 6
    with engine.connect() as observer:
        while time.monotonic() < deadline:
            blocked = observer.execute(
                text("SELECT :blocker = ANY(pg_blocking_pids(:waiting))"),
                {"blocker": blocker_pid, "waiting": waiting_pid},
            ).scalar_one()
            observer.rollback()
            if blocked:
                return
            assert not completed.is_set(), "Social writer completed instead of waiting"
            time.sleep(0.02)
    raise AssertionError("PostgreSQL did not show the social writer blocked by admin freeze")


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="Requires PostgreSQL row locks")
@pytest.mark.parametrize("ordering", ["admin_first", "target_first"])
def test_alliance_invitation_lock_does_not_deadlock_admin_audit_fk(
    db_session,
    ordering,
):
    from sqlalchemy import event

    from app.services import admin as admin_service

    world = db_session.query(models.World).first()
    inviter, invitee = _admin_social_pair(db_session, world, ordering, "invite-freeze")
    alliance = _alliance(db_session, world, inviter)

    freeze_locked = threading.Event()
    release_freeze = threading.Event()
    invitee_locked = threading.Event()
    invite_done = threading.Event()
    backend_pids = {}
    invitation_locks = []
    results = []
    errors = []
    result_lock = threading.Lock()

    def set_lock_timeouts(connection, cursor, statement, parameters, context, executemany):
        thread_name = threading.current_thread().name
        if thread_name not in {"g7-invitation-freeze", "g7-invitation-writer"}:
            return
        cursor.execute("SET LOCAL lock_timeout = '8s'")
        cursor.execute("SET LOCAL statement_timeout = '10s'")

    def pause_freeze_after_target_lock(
        connection,
        cursor,
        statement,
        parameters,
        context,
        executemany,
    ):
        sql = statement.lower()
        if (
            threading.current_thread().name == "g7-invitation-freeze"
            and "from users" in sql
            and "for update" in sql
        ):
            backend_pids["freeze"] = connection.connection.driver_connection.info.backend_pid
            freeze_locked.set()
            if not release_freeze.wait(timeout=10):
                raise TimeoutError("test did not release the admin freeze lock")

    def observe_invitation_target_lock(
        connection,
        cursor,
        statement,
        parameters,
        context,
        executemany,
    ):
        sql = statement.lower()
        if (
            threading.current_thread().name == "g7-invitation-writer"
            and "from users" in sql
            and ("for update" in sql or "for no key update" in sql)
        ):
            invitation_locks.append(sql)
            backend_pids["invite"] = connection.connection.driver_connection.info.backend_pid
            invitee_locked.set()

    def freeze_inviter():
        session = SessionLocal()
        try:
            actor = session.query(models.User).filter_by(id=invitee.id).one()
            admin_service.set_user_freeze(
                session,
                inviter.id,
                is_frozen=True,
                reason="G7 invitation/audit FK interleaving",
                admin_user=actor,
            )
            with result_lock:
                results.append("frozen")
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()

    def invite():
        session = SessionLocal()
        try:
            actor = session.query(models.User).filter_by(id=inviter.id).one()
            invitation = alliance_service.invite_member(
                session,
                alliance.id,
                actor,
                invitee.id,
            )
            with result_lock:
                results.append(("invited", invitation.id))
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()
            invite_done.set()

    event.listen(engine, "before_cursor_execute", set_lock_timeouts)
    event.listen(engine, "after_cursor_execute", pause_freeze_after_target_lock)
    event.listen(engine, "after_cursor_execute", observe_invitation_target_lock)
    freeze_thread = threading.Thread(target=freeze_inviter, name="g7-invitation-freeze")
    invite_thread = threading.Thread(target=invite, name="g7-invitation-writer")
    try:
        freeze_thread.start()
        assert freeze_locked.wait(timeout=5), "Admin freeze did not lock inviter"
        invite_thread.start()
        assert invitee_locked.wait(timeout=5), "Invitation did not lock its target"
        _wait_for_backend_block(
            backend_pids["freeze"],
            backend_pids["invite"],
            invite_done,
        )
    finally:
        release_freeze.set()
        if freeze_thread.ident is not None:
            freeze_thread.join(timeout=12)
        if invite_thread.ident is not None:
            invite_thread.join(timeout=12)
        event.remove(engine, "before_cursor_execute", set_lock_timeouts)
        event.remove(engine, "after_cursor_execute", pause_freeze_after_target_lock)
        event.remove(engine, "after_cursor_execute", observe_invitation_target_lock)

    assert not freeze_thread.is_alive(), "Admin freeze/audit deadlocked"
    assert not invite_thread.is_alive(), "Invitation write deadlocked"
    assert errors == [], [repr(error) for error in errors]
    assert results.count("frozen") == 1
    assert len([result for result in results if isinstance(result, tuple)]) == 1
    assert len(invitation_locks) == 1
    assert "for no key update" in invitation_locks[0]

    db_session.expire_all()
    assert db_session.query(models.User).filter_by(id=inviter.id).one().is_frozen is True
    assert (
        db_session.query(models.AllianceInvitation)
        .filter_by(alliance_id=alliance.id, invited_user_id=invitee.id, status="pending")
        .count()
        == 1
    )
    assert (
        db_session.query(models.Log)
        .filter_by(action="set_user_freeze", target_id=inviter.id)
        .count()
        == 1
    )


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="Requires PostgreSQL row locks")
@pytest.mark.parametrize(
    "operation",
    ["private_http", "private_websocket", "mass_message", "privacy_block"],
)
@pytest.mark.parametrize("ordering", ["admin_first", "target_first"])
def test_admin_freeze_audit_does_not_deadlock_social_foreign_keys(
    db_session,
    user,
    client,
    operation,
    ordering,
):
    from sqlalchemy import event
    from starlette.websockets import WebSocketDisconnect

    from app.database import get_db
    from app.main import app
    from app.routers import message as message_router
    from app.routers.auth import create_access_token
    from app.services import admin as admin_service
    from app.services import social_privacy

    world = db_session.query(models.World).first()
    admin, target = _admin_social_pair(db_session, world, ordering, operation)
    initial_auth_version = target.auth_version
    target_username = target.username
    alliance = None
    if operation == "mass_message":
        alliance = _alliance(db_session, world, admin, target)

    previous_db_override = app.dependency_overrides.get(get_db)
    if operation == "private_websocket":
        def isolated_db():
            session = SessionLocal()
            try:
                yield session
            finally:
                session.rollback()
                session.close()

        app.dependency_overrides[get_db] = isolated_db

    admin_locked = threading.Event()
    release_admin = threading.Event()
    social_lock_started = threading.Event()
    social_done = threading.Event()
    socket_ready = threading.Event()
    send_socket_message = threading.Event()
    backend_pids = {}
    social_lock_sql = []
    outcomes = []
    errors = []
    result_lock = threading.Lock()

    def set_lock_timeout(connection, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if "users" in sql and ("for update" in sql or "for no key update" in sql):
            cursor.execute("SET LOCAL lock_timeout = '8s'")
            cursor.execute("SET LOCAL statement_timeout = '12s'")

    def pause_admin_after_target_lock(connection, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if (
            threading.current_thread().name == "g7-admin-freeze"
            and "users" in sql
            and "for update" in sql
        ):
            backend_pids["admin"] = connection.connection.driver_connection.info.backend_pid
            admin_locked.set()
            if not release_admin.wait(timeout=10):
                raise TimeoutError("test did not release the admin freeze lock")

    def observe_social_user_lock(connection, cursor, statement, parameters, context, executemany):
        sql = statement.lower()
        if "users" in sql and "for no key update" in sql:
            backend_pids["social"] = connection.connection.driver_connection.info.backend_pid
            social_lock_sql.append(sql)
            social_lock_started.set()

    def freeze_target():
        session = SessionLocal()
        try:
            admin_user = session.query(models.User).filter_by(id=admin.id).one()
            admin_service.set_user_freeze(
                session,
                target.id,
                is_frozen=True,
                reason="G7 concurrency probe",
                admin_user=admin_user,
            )
            with result_lock:
                outcomes.append(("frozen",))
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()

    def write_social_operation():
        session = SessionLocal()
        try:
            if operation == "private_http":
                sender = session.query(models.User).filter_by(id=target.id).one()
                message_router.send_message(
                    schemas.MessageCreate(
                        receiver_id=admin.id,
                        subject="G7 freeze interleaving",
                        content="One private request racing with freeze",
                    ),
                    session,
                    sender,
                )
                result = ("private_sent",)
            elif operation == "mass_message":
                sender = session.query(models.User).filter_by(id=admin.id).one()
                alliance_service.send_mass_message(
                    session,
                    alliance.id,
                    sender,
                    "G7 freeze interleaving",
                    "One alliance mass send racing with freeze",
                )
                result = ("mass_sent",)
            else:
                social_privacy.block_user(session, admin.id, target.id, world.id)
                result = ("blocked",)
            with result_lock:
                outcomes.append(result)
        except HTTPException as exc:
            session.rollback()
            with result_lock:
                outcomes.append(("http_error", exc.status_code))
        except Exception as exc:
            session.rollback()
            with result_lock:
                errors.append(exc)
        finally:
            session.close()
            social_done.set()

    def write_websocket_message():
        token = create_access_token(
            {"sub": target_username, "type": "access", "ver": initial_auth_version}
        )
        try:
            with client.websocket_connect(
                f"/chat/private?token={token}&receiver_id={admin.id}"
            ) as socket:
                socket_ready.set()
                if not send_socket_message.wait(timeout=10):
                    raise TimeoutError("test did not trigger the WebSocket send")
                socket.send_json({"content": "One WebSocket message racing with freeze"})
                try:
                    response = socket.receive_json()
                    with result_lock:
                        outcomes.append(("websocket_response", response))
                except WebSocketDisconnect as exc:
                    with result_lock:
                        outcomes.append(("websocket_disconnect", exc.code))
        except Exception as exc:
            with result_lock:
                errors.append(exc)
        finally:
            social_done.set()

    event.listen(engine, "before_cursor_execute", set_lock_timeout)
    event.listen(engine, "after_cursor_execute", pause_admin_after_target_lock)
    event.listen(engine, "before_cursor_execute", observe_social_user_lock)
    freeze_thread = threading.Thread(target=freeze_target, name="g7-admin-freeze")
    social_thread = None
    try:
        if operation == "private_websocket":
            social_thread = threading.Thread(
                target=write_websocket_message,
                name="g7-freeze-websocket-writer",
            )
            social_thread.start()
            assert socket_ready.wait(timeout=5), "private WebSocket did not connect"

        freeze_thread.start()
        assert admin_locked.wait(timeout=5), "admin did not lock the target user"

        if operation != "private_websocket":
            social_thread = threading.Thread(
                target=write_social_operation,
                name="g7-freeze-social-writer",
            )
            social_thread.start()
        else:
            send_socket_message.set()

        assert social_lock_started.wait(timeout=5), "social write did not request its user locks"
        _wait_for_backend_block(
            backend_pids["admin"],
            backend_pids["social"],
            social_done,
        )
    finally:
        release_admin.set()
        send_socket_message.set()
        freeze_thread.join(timeout=12)
        if social_thread is not None:
            social_thread.join(timeout=12)
        event.remove(engine, "before_cursor_execute", set_lock_timeout)
        event.remove(engine, "after_cursor_execute", pause_admin_after_target_lock)
        event.remove(engine, "before_cursor_execute", observe_social_user_lock)
        if operation == "private_websocket":
            if previous_db_override is None:
                app.dependency_overrides.pop(get_db, None)
            else:
                app.dependency_overrides[get_db] = previous_db_override

    assert not freeze_thread.is_alive(), "Admin freeze/audit deadlocked"
    assert social_thread is not None and not social_thread.is_alive(), "Social writer deadlocked"
    assert errors == [], [repr(error) for error in errors]
    assert outcomes.count(("frozen",)) == 1
    assert len(social_lock_sql) == 1
    assert "for no key update" in social_lock_sql[0]

    db_session.expire_all()
    frozen_target = db_session.query(models.User).filter_by(id=target.id).one()
    assert frozen_target.is_frozen is True
    assert frozen_target.auth_version == initial_auth_version + 1
    assert (
        db_session.query(models.Log)
        .filter_by(action="set_user_freeze", target_id=target.id)
        .count()
        == 1
    )
    if operation == "private_http":
        assert ("http_error", 401) in outcomes
        assert db_session.query(models.Message).count() == 0
        assert db_session.query(models.Notification).count() == 0
    elif operation == "private_websocket":
        assert ("websocket_disconnect", 1008) in outcomes
        assert db_session.query(models.ChatMessage).count() == 0
    elif operation == "mass_message":
        assert ("mass_sent",) in outcomes
        assert db_session.query(models.Message).filter_by(world_id=world.id).count() == 2
        assert db_session.query(models.Notification).count() == 2
    else:
        assert ("blocked",) in outcomes
        assert (
            db_session.query(models.UserBlock)
            .filter_by(blocker_id=admin.id, blocked_id=target.id, world_id=world.id)
            .count()
            == 1
        )
        assert db_session.query(models.Message).count() == 0


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="Requires PostgreSQL row locks")
@pytest.mark.parametrize("ordering", ["admin_first", "target_first"])
def test_hero_lazy_user_lock_allows_admin_audit_foreign_key(db_session, user, ordering):
    import threading

    from sqlalchemy import event

    from app.services import admin as admin_service

    world = db_session.query(models.World).first()
    admin, target = _admin_social_pair(db_session, world, ordering, "hero")
    city = models.City(
        name=f"G7 freeze hero city {ordering}",
        owner_id=admin.id,
        world_id=world.id,
        x=72,
        y=72,
    )
    db_session.add(city)
    db_session.commit()

    db_session.query(models.Hero).filter_by(user_id=admin.id, world_id=world.id).delete(
        synchronize_session=False
    )
    db_session.commit()
    assert (
        db_session.query(models.Hero)
        .filter_by(user_id=admin.id, world_id=world.id)
        .count()
        == 0
    )

    lock_sql = []
    caller_thread = threading.get_ident()

    def observe_hero_user_lock(connection, cursor, statement, parameters, context, executemany):
        if (
            threading.get_ident() == caller_thread
            and connection.info.get("capture_hero_user_lock")
            and "users" in statement.lower()
        ):
            lock_sql.append(statement.lower())

    event.listen(engine, "before_cursor_execute", observe_hero_user_lock)
    hero_session = SessionLocal()
    hero_connection = hero_session.connection()
    connection_info = hero_connection.info
    connection_info["capture_hero_user_lock"] = True
    try:
        hero = hero_service.get_hero(hero_session, admin.id, world.id)
    finally:
        connection_info.pop("capture_hero_user_lock", None)
        hero_session.close()
        event.remove(engine, "before_cursor_execute", observe_hero_user_lock)
    assert hero.world_id == world.id
    assert lock_sql and all(
        "for no key update" in statement for statement in lock_sql
    ), lock_sql

    hero_lock_session = SessionLocal()
    freeze_session = SessionLocal()
    try:
        hero_lock_session.execute(text("SET LOCAL lock_timeout = '3s'"))
        hero_lock_session.execute(
            text("SELECT id FROM users WHERE id = :user_id FOR NO KEY UPDATE"),
            {"user_id": admin.id},
        ).one()
        freeze_session.execute(text("SET LOCAL lock_timeout = '3s'"))
        admin_user = freeze_session.query(models.User).filter_by(id=admin.id).one()
        admin_service.set_user_freeze(
            freeze_session,
            target.id,
            is_frozen=True,
            reason="G7 hero audit FK probe",
            admin_user=admin_user,
        )
    finally:
        hero_lock_session.rollback()
        hero_lock_session.close()
        freeze_session.close()

    db_session.expire_all()
    assert db_session.query(models.Hero).filter_by(user_id=admin.id, world_id=world.id).count() == 1
    assert (
        db_session.query(models.Log)
        .filter_by(action="set_user_freeze", target_id=target.id)
        .count()
        == 1
    )


@pytest.mark.parametrize("lifecycle", ["paused", "closed"])
def test_admin_freeze_remains_available_when_private_sends_are_world_gated(
    db_session,
    user,
    lifecycle,
):
    from app.routers import message as message_router
    from app.services import admin as admin_service

    world = db_session.query(models.World).first()
    admin, target = _admin_social_pair(db_session, world, "admin_first", lifecycle)
    world.lifecycle_status = lifecycle
    world.is_active = False
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        message_router.send_message(
            schemas.MessageCreate(
                receiver_id=admin.id,
                subject="Paused-world freeze probe",
                content="This write must be rejected before insertion",
            ),
            db_session,
            target,
        )
    assert exc.value.status_code == 409
    db_session.rollback()

    admin_service.set_user_freeze(
        db_session,
        target.id,
        is_frozen=True,
        reason="World-independent admin freeze",
        admin_user=admin,
    )
    db_session.expire_all()
    assert db_session.query(models.User).filter_by(id=target.id).one().is_frozen is True
    assert db_session.query(models.Message).count() == 0
    assert db_session.query(models.Notification).count() == 0
    assert (
        db_session.query(models.Log)
        .filter_by(action="set_user_freeze", target_id=target.id)
        .count()
        == 1
    )
    assert (
        db_session.query(models.World).filter_by(id=world.id).one().lifecycle_status
        == lifecycle
    )
