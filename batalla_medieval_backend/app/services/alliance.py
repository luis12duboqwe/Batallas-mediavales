import asyncio
from typing import List

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, schemas
from ..utils import utc_now
from ..schemas.message import MESSAGE_CONTENT_MAX_LENGTH, MESSAGE_SUBJECT_MAX_LENGTH
from . import socket_manager
from . import quest as quest_service
from . import premium as premium_service
from . import world_lifecycle

RANK_MEMBER = schemas.RANK_MEMBER
RANK_GENERAL = schemas.RANK_GENERAL
RANK_LEADER = schemas.RANK_LEADER


def get_alliance_or_404(
    db: Session,
    alliance_id: int,
    *,
    world_id: int | None = None,
) -> models.Alliance:
    query = db.query(models.Alliance).filter(models.Alliance.id == alliance_id)
    if world_id is not None:
        query = query.filter(models.Alliance.world_id == world_id)
    alliance = query.first()
    if not alliance:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alliance not found")
    return alliance


def get_membership(
    db: Session,
    alliance_id: int,
    user_id: int,
) -> models.AllianceMember | None:
    return (
        db.query(models.AllianceMember)
        .filter(
            models.AllianceMember.alliance_id == alliance_id,
            models.AllianceMember.user_id == user_id,
        )
        .populate_existing()
        .first()
    )


def get_membership_in_world(
    db: Session,
    user_id: int,
    world_id: int,
) -> models.AllianceMember | None:
    """Return a user's alliance membership in one world, never globally."""

    return (
        db.query(models.AllianceMember)
        .join(models.Alliance, models.Alliance.id == models.AllianceMember.alliance_id)
        .filter(
            models.AllianceMember.user_id == user_id,
            models.Alliance.world_id == world_id,
        )
        .first()
    )


def require_membership(
    db: Session,
    alliance_id: int,
    user_id: int,
) -> models.AllianceMember:
    membership = get_membership(db, alliance_id, user_id)
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not a member of this alliance",
        )
    return membership


def _require_player_world(db: Session, user_id: int, world_id: int) -> None:
    membership = (
        db.query(models.PlayerWorld)
        .filter(
            models.PlayerWorld.user_id == user_id,
            models.PlayerWorld.world_id == world_id,
        )
        .first()
    )
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Player has not joined this world",
        )


def create_alliance(
    db: Session,
    payload: schemas.AllianceCreate,
    founder: models.User,
) -> models.Alliance:
    try:
        world = world_lifecycle.require_world_open(db, payload.world_id, lock=True)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="World not available",
        ) from exc

    _require_player_world(db, founder.id, payload.world_id)
    if get_membership_in_world(db, founder.id, payload.world_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Player already belongs to an alliance in this world",
        )

    existing = (
        db.query(models.Alliance)
        .filter(
            models.Alliance.name == payload.name,
            models.Alliance.world_id == payload.world_id,
        )
        .first()
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Alliance name already used",
        )

    alliance = models.Alliance(
        name=payload.name,
        description=payload.description,
        diplomacy="neutral",
        leader_id=founder.id,
        world_id=payload.world_id,
    )
    db.add(alliance)
    db.flush()

    membership = models.AllianceMember(
        alliance_id=alliance.id,
        user_id=founder.id,
        rank=RANK_LEADER,
    )
    db.add(membership)
    db.commit()
    db.refresh(alliance)

    from .achievement import update_achievement_progress

    update_achievement_progress(db, founder.id, "join_alliance", world_id=alliance.world_id, absolute_value=1)
    return alliance


def invite_member(
    db: Session,
    alliance_id: int,
    inviter: models.User,
    target_user_id: int,
) -> models.AllianceInvitation:
    alliance = get_alliance_or_404(db, alliance_id)
    world_lifecycle.require_world_open_http(db, alliance.world_id)
    (
        db.query(models.User)
        .filter(models.User.id == target_user_id)
        .with_for_update(key_share=True)
        .execution_options(compiled_cache=None)
        .populate_existing()
        .one_or_none()
    )
    inviter_membership = require_membership(db, alliance_id, inviter.id)
    if inviter_membership.rank < RANK_GENERAL:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient rank to invite members",
        )

    _require_player_world(db, target_user_id, alliance.world_id)
    if get_membership_in_world(db, target_user_id, alliance.world_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User already in an alliance in this world",
        )

    existing_invite = (
        db.query(models.AllianceInvitation)
        .filter(
            models.AllianceInvitation.alliance_id == alliance_id,
            models.AllianceInvitation.invited_user_id == target_user_id,
            models.AllianceInvitation.status == "pending",
        )
        .first()
    )
    if existing_invite:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Pending invitation already exists",
        )

    invitation = models.AllianceInvitation(
        alliance_id=alliance.id,
        invited_user_id=target_user_id,
        invited_by_id=inviter.id,
        status="pending",
    )
    try:
        with db.begin_nested():
            db.add(invitation)
            db.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An invitation already exists for this user",
        ) from exc
    db.commit()
    db.refresh(invitation)
    return invitation


def accept_invitation(
    db: Session,
    invitation_id: int,
    user: models.User,
) -> models.AllianceMember:
    try:
        invitation = (
            db.query(models.AllianceInvitation)
            .filter(models.AllianceInvitation.id == invitation_id)
            .one_or_none()
        )
        if not invitation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Invitation not found",
            )
        alliance = get_alliance_or_404(db, invitation.alliance_id)
        world_lifecycle.require_world_open_http(db, alliance.world_id)
        invitation = (
            db.query(models.AllianceInvitation)
            .filter(models.AllianceInvitation.id == invitation_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        if not invitation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Invitation not found",
            )
        if invitation.invited_user_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invitation not for this user",
            )
        if invitation.status != "pending":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invitation already processed",
            )

        locked_user = (
            db.query(models.User)
            .filter(models.User.id == user.id)
            .with_for_update(key_share=True)
            .execution_options(compiled_cache=None)
            .populate_existing()
            .one()
        )
        _require_player_world(db, locked_user.id, alliance.world_id)
        if get_membership_in_world(db, locked_user.id, alliance.world_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="User already in an alliance in this world",
            )

        membership = models.AllianceMember(
            alliance_id=invitation.alliance_id,
            user_id=locked_user.id,
            rank=RANK_MEMBER,
        )
        db.add(membership)
        invitation.status = "accepted"
        invitation.responded_at = utc_now()
        db.commit()
        db.refresh(membership)
    except Exception:
        db.rollback()
        raise

    from .achievement import update_achievement_progress

    update_achievement_progress(db, user.id, "join_alliance", world_id=alliance.world_id, absolute_value=1)
    quest_service.handle_event(db, user, "alliance_joined")
    return membership


def leave_alliance(
    db: Session,
    user: models.User,
    world_id: int | None = None,
) -> None:
    resolved_world_id = world_id if world_id is not None else user.world_id
    if resolved_world_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active world selected",
        )
    world_lifecycle.require_world_open_http(db, resolved_world_id)
    membership = get_membership_in_world(db, user.id, resolved_world_id)
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User is not part of an alliance in this world",
        )

    alliance = membership.alliance
    if membership.rank == RANK_LEADER:
        other_members = (
            db.query(models.AllianceMember)
            .filter(
                models.AllianceMember.alliance_id == alliance.id,
                models.AllianceMember.id != membership.id,
            )
            .count()
        )
        if other_members:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Leader must transfer leadership before leaving",
            )
        alliance.leader_id = None
    db.delete(membership)
    db.commit()


def update_alliance(
    db: Session,
    alliance_id: int,
    actor: models.User,
    payload: schemas.AllianceUpdate,
) -> models.Alliance:
    alliance = get_alliance_or_404(db, alliance_id)
    world_lifecycle.require_world_open_http(db, alliance.world_id)
    actor_membership = require_membership(db, alliance_id, actor.id)
    if actor_membership.rank < RANK_GENERAL:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient rank to update alliance",
        )

    if payload.description is not None:
        alliance.description = payload.description
    if payload.diplomacy is not None:
        alliance.diplomacy = payload.diplomacy

    db.commit()
    db.refresh(alliance)
    return alliance


def _require_management_rights(
    actor_membership: models.AllianceMember,
    target_membership: models.AllianceMember,
) -> None:
    if actor_membership.rank < RANK_GENERAL:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient rank for this action",
        )
    if actor_membership.alliance_id != target_membership.alliance_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Members not in same alliance",
        )
    if actor_membership.rank <= target_membership.rank:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot manage member of equal or higher rank",
        )


def promote_member(
    db: Session,
    alliance_id: int,
    actor: models.User,
    target_member_id: int,
) -> models.AllianceMember:
    alliance = get_alliance_or_404(db, alliance_id)
    world_lifecycle.require_world_open_http(db, alliance.world_id)
    actor_membership = require_membership(db, alliance.id, actor.id)
    target_membership = (
        db.query(models.AllianceMember)
        .filter(
            models.AllianceMember.id == target_member_id,
            models.AllianceMember.alliance_id == alliance.id,
        )
        .first()
    )
    if not target_membership:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
    _require_management_rights(actor_membership, target_membership)
    if target_membership.rank >= RANK_GENERAL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot promote beyond General",
        )
    target_membership.rank += 1
    db.commit()
    db.refresh(target_membership)
    return target_membership


def demote_member(
    db: Session,
    alliance_id: int,
    actor: models.User,
    target_member_id: int,
) -> models.AllianceMember:
    alliance = get_alliance_or_404(db, alliance_id)
    world_lifecycle.require_world_open_http(db, alliance.world_id)
    actor_membership = require_membership(db, alliance.id, actor.id)
    target_membership = (
        db.query(models.AllianceMember)
        .filter(
            models.AllianceMember.id == target_member_id,
            models.AllianceMember.alliance_id == alliance.id,
        )
        .first()
    )
    if not target_membership:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
    _require_management_rights(actor_membership, target_membership)
    if target_membership.rank <= RANK_MEMBER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot demote below Member",
        )
    target_membership.rank -= 1
    db.commit()
    db.refresh(target_membership)
    return target_membership


def kick_member(
    db: Session,
    alliance_id: int,
    actor: models.User,
    target_member_id: int,
) -> None:
    alliance = get_alliance_or_404(db, alliance_id)
    world_lifecycle.require_world_open_http(db, alliance.world_id)
    actor_membership = require_membership(db, alliance.id, actor.id)
    target_membership = (
        db.query(models.AllianceMember)
        .filter(
            models.AllianceMember.id == target_member_id,
            models.AllianceMember.alliance_id == alliance.id,
        )
        .first()
    )
    if not target_membership:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
    _require_management_rights(actor_membership, target_membership)
    db.delete(target_membership)
    db.commit()


def list_members(
    db: Session,
    alliance_id: int,
) -> List[schemas.AllianceMemberPublic]:
    alliance = get_alliance_or_404(db, alliance_id)
    memberships = (
        db.query(models.AllianceMember)
        .join(models.User, models.User.id == models.AllianceMember.user_id)
        .filter(models.AllianceMember.alliance_id == alliance.id)
        .all()
    )
    return [
        schemas.AllianceMemberPublic(
            id=membership.id,
            user_id=membership.user_id,
            username=membership.user.username,
            rank=membership.rank,
        )
        for membership in memberships
    ]


def post_chat_message(
    db: Session,
    alliance_id: int,
    author: models.User,
    payload: schemas.AllianceChatMessageCreate,
) -> models.AllianceChatMessage:
    alliance = get_alliance_or_404(db, alliance_id)
    world_lifecycle.require_world_open_http(db, alliance.world_id)
    require_membership(db, alliance.id, author.id)
    message = models.AllianceChatMessage(
        alliance_id=alliance.id,
        user_id=author.id,
        message=payload.message,
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    return message


def list_chat_messages(
    db: Session,
    alliance_id: int,
    viewer: models.User,
) -> List[schemas.AllianceChatMessageRead]:
    alliance = get_alliance_or_404(db, alliance_id)
    require_membership(db, alliance.id, viewer.id)
    messages = (
        db.query(models.AllianceChatMessage)
        .filter(models.AllianceChatMessage.alliance_id == alliance.id)
        .order_by(models.AllianceChatMessage.created_at.asc())
        .all()
    )
    return [
        schemas.AllianceChatMessageRead(
            id=message.id,
            alliance_id=message.alliance_id,
            user_id=message.user_id,
            username=message.user.username,
            message=message.message,
            created_at=message.created_at,
        )
        for message in messages
    ]


def get_user_invitations(
    db: Session,
    user_id: int,
    world_id: int,
) -> List[schemas.AllianceInvitationRead]:
    return (
        db.query(models.AllianceInvitation)
        .join(models.Alliance, models.Alliance.id == models.AllianceInvitation.alliance_id)
        .filter(
            models.AllianceInvitation.invited_user_id == user_id,
            models.AllianceInvitation.status == "pending",
            models.Alliance.world_id == world_id,
        )
        .all()
    )


def send_mass_message(
    db: Session,
    alliance_id: int,
    sender: models.User,
    subject: str,
    content: str,
):
    expected_auth_version = sender.auth_version
    subject = str(subject).strip()
    content = str(content).strip()
    if not subject or not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subject and content cannot be empty",
        )
    prefixed_subject = f"[ALLIANCE] {subject}"
    if (
        len(prefixed_subject) > MESSAGE_SUBJECT_MAX_LENGTH
        or len(content) > MESSAGE_CONTENT_MAX_LENGTH
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Message exceeds the supported length",
        )

    alliance = get_alliance_or_404(db, alliance_id)
    world_lifecycle.require_world_open_http(db, alliance.world_id)
    membership = require_membership(db, alliance_id, sender.id)
    if membership.rank not in [RANK_LEADER, RANK_GENERAL]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient rank",
        )

    try:
        memberships = (
            db.query(models.AllianceMember)
            .filter(models.AllianceMember.alliance_id == alliance_id)
            .order_by(models.AllianceMember.user_id.asc())
            .all()
        )
        recipient_ids = [member.user_id for member in memberships]
        recipients = (
            db.query(models.User)
            .filter(models.User.id.in_(recipient_ids))
            .order_by(models.User.id.asc())
            .with_for_update(key_share=True)
            .execution_options(compiled_cache=None)
            .populate_existing()
            .all()
        )
        recipients_by_id = {recipient.id: recipient for recipient in recipients}
        locked_sender = recipients_by_id.get(sender.id)
        if locked_sender is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Sender is no longer an alliance member",
            )
        if (
            locked_sender.is_frozen
            or locked_sender.auth_version != expected_auth_version
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Could not validate credentials",
                headers={"WWW-Authenticate": "Bearer"},
            )

        premium_statuses = (
            db.query(models.PremiumStatus)
            .filter(models.PremiumStatus.user_id.in_(recipient_ids))
            .order_by(models.PremiumStatus.user_id.asc())
            .with_for_update()
            .populate_existing()
            .all()
        )
        limits = {
            premium_status.user_id: premium_service.get_message_limit(premium_status)
            for premium_status in premium_statuses
        }
        notifications = []
        for recipient_id in recipient_ids:
            inbox_query = db.query(models.Message).filter(
                models.Message.receiver_id == recipient_id,
                models.Message.world_id == alliance.world_id,
            )
            limit = limits.get(recipient_id, premium_service.BASE_MESSAGE_LIMIT)
            inbox_count = inbox_query.count()
            if inbox_count >= limit:
                excess_count = inbox_count - limit + 1
                oldest_messages = (
                    inbox_query.order_by(
                        models.Message.timestamp.asc(),
                        models.Message.id.asc(),
                    )
                    .with_for_update()
                    .limit(excess_count)
                    .all()
                )
                for oldest_message in oldest_messages:
                    db.delete(oldest_message)

            db.add(
                models.Message(
                    sender_id=sender.id,
                    receiver_id=recipient_id,
                    world_id=alliance.world_id,
                    subject=prefixed_subject,
                    content=content,
                    timestamp=utc_now(),
                )
            )
            notification = models.Notification(
                user_id=recipient_id,
                title="New Alliance Message",
                body=f"Alliance message: {subject}",
                type="message_received",
            )
            db.add(notification)
            notifications.append((recipient_id, notification))

        db.flush()
        notification_payloads = []
        for recipient_id, notification in notifications:
            notification_payloads.append(
                (
                    recipient_id,
                    {
                        "id": notification.id,
                        "title": notification.title,
                        "body": notification.body,
                        "type": notification.type,
                        "created_at": notification.created_at.isoformat(),
                        "read": notification.read,
                    },
                )
            )
        db.commit()
    except Exception:
        db.rollback()
        raise

    for recipient_id, payload in notification_payloads:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(socket_manager.notify_user(recipient_id, "notification", payload))
        except RuntimeError:
            try:
                asyncio.run(socket_manager.notify_user(recipient_id, "notification", payload))
            except Exception:
                pass
        except Exception:
            pass
    return {"count": len(notifications)}
