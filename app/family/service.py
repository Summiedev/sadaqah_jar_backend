"""Family domain service layer.

All business logic and authorization lives here.
Routers are thin — they parse requests, call services, and return responses.

Permission model
----------------
- Owner: full control, can delete family, change roles, remove any member
- Admin: can manage members, goals, prayers, reflections; cannot delete family or change roles
- Member: can create goals, prayers, reflections; cannot manage other members

Domain events
-------------
Services return FamilyEvent dataclass instances for important actions.
These are logged to the activity timeline and prepared for future event bus consumption.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
import secrets

from app.family.exceptions import (
    BusinessRuleException,
    FamilyMembershipConflictException,
    FamilyNotFoundException,
    FamilyPermissionDeniedException,
    GoalAlreadyCompletedException,
    GoalNotFoundException,
    InvitationExpiredException,
    InvitationNotFoundException,
    InvalidInviteCodeException,
    MemberNotFoundException,
    MilestoneNotFoundException,
    PrayerRequestNotFoundException,
    ReflectionNotFoundException,
    SettingsNotFoundException,
)
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.envelope import Meta
from app.family import repository as repo
from app.family.models import (
    EventType,
    FamilyRole,
    InvitationStatus,
    Family,
    FamilyInvitation,
    FamilyMember,
    FamilyGoal,
    FamilyGoalMilestone,
    PrayerRequest,
    PrayerComment,
    FamilyReflection,
    FamilyReflectionComment,
    FamilySettings,
    FamilyIntention,
    FamilyIntentionContribution,
)
from app.models.sadaqah_log import SadaqahLog
from app.core.ws_manager import manager as ws_manager
from app.family.schemas import (
    FamilyCreate,
    FamilyUpdate,
    GoalCreate,
    GoalUpdate,
    PrayerRequestCreate,
    PrayerCommentCreate,
    PrayerCommentResponse,
    PrayerRespond,
    ReflectionCreate,
    ReflectionEncourage,
    SettingsUpdate,
    MemberRoleUpdate,
    JoinRequest,
    FamilyResponse,
    FamilyDetailResponse,
    FamilyMemberResponse,
    FamilyGoalResponse,
    FamilyGoalMilestoneCreate,
    FamilyGoalMilestoneUpdate,
    FamilyGoalMilestoneResponse,
    PrayerRequestResponse,
    ReflectionResponse,
    ReflectionCommentCreate,
    ReflectionCommentResponse,
    ActivityResponse,
    ActivityPage,
    InvitationCreate,
    FamilyIntentionCreate,
    FamilyIntentionContributionUpdate,
    FamilyIntentionResponse,
)


# ---------------------------------------------------------------------------
# Domain Events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FamilyEvent:
    event_type: EventType
    family_id: int
    actor_id: int | None
    timestamp: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None)
    )
    extra: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Permission helpers
# ---------------------------------------------------------------------------


class Permission:
    """Granular permissions mapped to roles."""

    MANAGE_FAMILY = "manage_family"  # update name, cover, delete
    MANAGE_MEMBERS = "manage_members"  # remove members
    MANAGE_ROLES = "manage_roles"  # change member roles
    CREATE_INVITATION = "create_invitation"
    CANCEL_INVITATION = "cancel_invitation"
    MANAGE_GOALS = "manage_goals"  # create, update, archive any goal
    MANAGE_OWN_GOALS = "manage_own_goals"  # update/archive own goal
    CREATE_PRAYER = "create_prayer"
    ANSWER_PRAYER = "answer_prayer"  # mark own prayer as answered
    CREATE_REFLECTION = "create_reflection"
    MANAGE_SETTINGS = "manage_settings"
    MANAGE_SHARED_INTENTION = "manage_shared_intention"
    VIEW_ACTIVITY = "view_activity"
    VIEW_MEMBERS = "view_members"
    LEAVE_FAMILY = "leave_family"


ROLE_PERMISSIONS: dict[FamilyRole, set[str]] = {
    FamilyRole.OWNER: {
        Permission.MANAGE_FAMILY,
        Permission.MANAGE_MEMBERS,
        Permission.MANAGE_ROLES,
        Permission.CREATE_INVITATION,
        Permission.CANCEL_INVITATION,
        Permission.MANAGE_GOALS,
        Permission.CREATE_PRAYER,
        Permission.ANSWER_PRAYER,
        Permission.CREATE_REFLECTION,
        Permission.MANAGE_SETTINGS,
        Permission.MANAGE_SHARED_INTENTION,
        Permission.VIEW_ACTIVITY,
        Permission.VIEW_MEMBERS,
        Permission.LEAVE_FAMILY,
    },
    FamilyRole.ADMIN: {
        Permission.MANAGE_MEMBERS,
        Permission.CREATE_INVITATION,
        Permission.CANCEL_INVITATION,
        Permission.MANAGE_GOALS,
        Permission.CREATE_PRAYER,
        Permission.ANSWER_PRAYER,
        Permission.CREATE_REFLECTION,
        Permission.MANAGE_SETTINGS,
        Permission.MANAGE_SHARED_INTENTION,
        Permission.VIEW_ACTIVITY,
        Permission.VIEW_MEMBERS,
        Permission.LEAVE_FAMILY,
    },
    FamilyRole.MEMBER: {
        Permission.MANAGE_OWN_GOALS,
        Permission.CREATE_INVITATION,
        Permission.CREATE_PRAYER,
        Permission.ANSWER_PRAYER,
        Permission.CREATE_REFLECTION,
        Permission.VIEW_ACTIVITY,
        Permission.VIEW_MEMBERS,
        Permission.LEAVE_FAMILY,
    },
}


def _require_permission(
    db: Session, family_id: int, user_id: int, permission: str
) -> FamilyMember:
    """Check that the user has the given permission for the family.

    Returns the FamilyMember record if authorized.
    Raises 403 if not a member or lacks permission.
    Raises 404 if the family doesn't exist.
    """
    family = repo.get_family_by_id(db, family_id)
    if not family:
        raise FamilyNotFoundException()

    member = repo.get_member(db, family_id, user_id)
    if not member:
        raise FamilyPermissionDeniedException("Not a member of this family")

    permissions = ROLE_PERMISSIONS.get(member.role, set())
    if permission not in permissions:
        raise FamilyPermissionDeniedException("Insufficient permissions")

    return member


def _require_family_access(db: Session, family_id: int, user_id: int) -> Family:
    """Verify the user is a member of the family. Returns the family."""
    family = repo.get_family_by_id(db, family_id)
    if not family:
        raise FamilyNotFoundException()

    member = repo.get_member(db, family_id, user_id)
    if not member:
        raise FamilyPermissionDeniedException("Not a member of this family")

    return family


def _log_and_return(
    db: Session,
    family_id: int,
    event_type: EventType,
    actor_id: int | None = None,
    extra: dict[str, Any] | None = None,
) -> FamilyEvent:
    """Log an activity and return the event."""
    repo.log_activity(
        db,
        family_id=family_id,
        event_type=event_type,
        actor_id=actor_id,
        extra=extra,
    )

    db.commit()
    return FamilyEvent(
        event_type=event_type,
        family_id=family_id,
        actor_id=actor_id,
        extra=extra,
    )


def _generate_invite_code() -> str:
    """Generate a unique invite code with 48 bits of entropy."""
    random_suffix = secrets.token_urlsafe(8)
    return f"MIZAN-{random_suffix}"


def _get_username(db: Session, user_id: int) -> str:
    """Get username for a user ID."""
    from app.users.models import User

    user = db.get(User, user_id)
    return user.username if user else "Unknown"


def _notify_family_members(
    db: Session,
    family_id: int,
    actor_id: int,
    activity_type: str,
    event_key: str | None = None,
) -> None:
    """Notify all family members (except the actor) of new activity.

    Uses the event handler which checks preferences and quiet hours.
    """
    from app.notifications.event_handlers import on_family_activity

    members = repo.list_members(db, family_id)
    actor_name = _get_username(db, actor_id)
    for member in members:
        if member.user_id == actor_id:
            continue
        on_family_activity(
            user_id=member.user_id,
            family_id=family_id,
            actor_name=actor_name,
            activity_type=activity_type,
            event_key=event_key,
        )


# ---------------------------------------------------------------------------
# Family CRUD
# ---------------------------------------------------------------------------


def create_family(
    db: Session, payload: FamilyCreate, user_id: int
) -> tuple[Family, FamilyEvent]:
    """Create a new family. The creator becomes the owner."""
    invite_code = _generate_invite_code()

    family = repo.create_family(
        db,
        name=payload.name,
        invite_code=invite_code,
        created_by=user_id,
        cover_icon=payload.cover_icon,
    )

    # Add creator as owner
    repo.add_member(db, family_id=family.id, user_id=user_id, role=FamilyRole.OWNER)

    db.commit()
    db.refresh(family)

    event = _log_and_return(
        db,
        family_id=family.id,
        event_type=EventType.FAMILY_CREATED,
        actor_id=user_id,
        extra={"name": payload.name},
    )

    # NOTE: this runs in a sync service invoked from a threadpool worker
    # (the route handler is `def`, not `async def`), so there is no running
    # event loop here — asyncio.create_task() would raise "no running event
    # loop" and 500 the request. Use the threadsafe scheduler, which hands the
    # coroutine to the main loop captured at startup and never raises.
    ws_manager.send_family_event_threadsafe(
        family.id,
        {"event_type": "family.created", "family_id": family.id, "actor_id": user_id},
    )

    return family, event


def _utc_day_start() -> datetime:
    """Midnight UTC for "today", matching the naive UTC timestamps we store."""
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)


def get_family_detail(
    db: Session, family_id: int, user_id: int
) -> FamilyDetailResponse:
    """Get family detail with members and goals."""
    family = _require_family_access(db, family_id, user_id)

    members = repo.list_members_with_usernames(db, family_id)
    goals = repo.list_family_goals(db, family_id)
    active_today = repo.member_ids_active_since(db, family_id, _utc_day_start())

    member_responses = []
    for m, username in members:
        member_responses.append(
            FamilyMemberResponse(
                id=m.id,
                user_id=m.user_id,
                username=username,
                role=m.role,
                joined_at=m.joined_at,
                contributed_today=m.user_id in active_today,
            )
        )

    goal_responses = []
    for g in goals:
        progress = (g.acts_done / g.acts_target) if g.acts_target > 0 else 0.0
        goal_responses.append(
            FamilyGoalResponse(
                id=g.id,
                title=g.title,
                subtitle=g.subtitle,
                progress=round(progress, 4),
                acts_done=g.acts_done,
                acts_target=g.acts_target,
                is_archived=g.is_archived,
                completed_at=g.completed_at,
                created_by=g.created_by,
                created_at=g.created_at,
            )
        )

    return FamilyDetailResponse(
        id=family.id,
        name=family.name,
        cover_icon=family.cover_icon,
        invite_code=family.invite_code,
        members=member_responses,
        goals=goal_responses,
        created_by=family.created_by,
        created_at=family.created_at,
    )


def list_user_families(db: Session, user_id: int) -> list[FamilyResponse]:
    """List all families the user belongs to."""
    results = []
    for (
        family,
        member_count,
        goal_count,
        goal_label,
        acts_done,
        acts_target,
        last_activity,
    ) in repo.list_user_family_summaries(db, user_id):
        acts_done = acts_done or 0
        acts_target = acts_target or 0
        progress = (acts_done / acts_target) if acts_target > 0 else 0.0
        now = datetime.now(timezone.utc)
        if now.month == 12:
            next_month = datetime(now.year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            next_month = datetime(now.year, now.month + 1, 1, tzinfo=timezone.utc)
        days_remaining = max(0, (next_month.date() - now.date()).days)

        results.append(
            FamilyResponse(
                id=family.id,
                name=family.name,
                cover_icon=family.cover_icon,
                invite_code=family.invite_code,
                member_count=member_count,
                goal_count=goal_count,
                goal_label=goal_label,
                acts_done=acts_done,
                acts_target=acts_target,
                progress=round(progress, 4),
                days_remaining=days_remaining if goal_label else None,
                last_activity=getattr(last_activity, "value", last_activity),
                created_by=family.created_by,
                created_at=family.created_at,
            )
        )

    return results


def _current_week_start() -> date:
    today = datetime.now(timezone.utc).date()
    return today - timedelta(days=today.weekday())


def _intention_response(
    db: Session, intention: FamilyIntention, user_id: int
) -> FamilyIntentionResponse:
    mine = (
        db.query(FamilyIntentionContribution)
        .filter(
            FamilyIntentionContribution.intention_id == intention.id,
            FamilyIntentionContribution.user_id == user_id,
        )
        .first()
    )
    contributor_count = (
        db.query(func.count(FamilyIntentionContribution.id))
        .filter(
            FamilyIntentionContribution.intention_id == intention.id,
            FamilyIntentionContribution.completed.is_(True),
        )
        .scalar()
        or 0
    )
    return FamilyIntentionResponse(
        id=intention.id,
        family_id=intention.family_id,
        week_start=intention.week_start,
        title=intention.title,
        prompt=intention.prompt,
        contributor_count=int(contributor_count),
        my_contribution_completed=bool(mine and mine.completed),
        my_private_note=mine.private_note if mine else None,
        created_by=intention.created_by,
        created_at=intention.created_at,
        updated_at=intention.updated_at,
    )


def get_current_intention(
    db: Session, family_id: int, user_id: int
) -> FamilyIntentionResponse | None:
    _require_family_access(db, family_id, user_id)
    intention = (
        db.query(FamilyIntention)
        .filter(
            FamilyIntention.family_id == family_id,
            FamilyIntention.week_start == _current_week_start(),
            FamilyIntention.deleted_at.is_(None),
        )
        .first()
    )
    return _intention_response(db, intention, user_id) if intention else None


def set_current_intention(
    db: Session,
    family_id: int,
    payload: FamilyIntentionCreate,
    user_id: int,
) -> FamilyIntentionResponse:
    _require_permission(db, family_id, user_id, Permission.MANAGE_SHARED_INTENTION)
    week_start = _current_week_start()
    intention = (
        db.query(FamilyIntention)
        .filter(
            FamilyIntention.family_id == family_id,
            FamilyIntention.week_start == week_start,
        )
        .first()
    )
    if intention and intention.deleted_at is not None:
        intention.deleted_at = None
    if intention:
        intention.title = payload.title
        intention.prompt = payload.prompt
        intention.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    else:
        intention = FamilyIntention(
            family_id=family_id,
            week_start=week_start,
            title=payload.title,
            prompt=payload.prompt,
            created_by=user_id,
        )
        db.add(intention)
    db.commit()
    db.refresh(intention)
    return _intention_response(db, intention, user_id)


def update_intention_contribution(
    db: Session,
    family_id: int,
    payload: FamilyIntentionContributionUpdate,
    user_id: int,
) -> FamilyIntentionResponse:
    _require_family_access(db, family_id, user_id)
    intention = (
        db.query(FamilyIntention)
        .filter(
            FamilyIntention.family_id == family_id,
            FamilyIntention.week_start == _current_week_start(),
            FamilyIntention.deleted_at.is_(None),
        )
        .first()
    )
    if not intention:
        raise BusinessRuleException("Your family has not chosen an intention yet")
    contribution = (
        db.query(FamilyIntentionContribution)
        .filter(
            FamilyIntentionContribution.intention_id == intention.id,
            FamilyIntentionContribution.user_id == user_id,
        )
        .first()
    )
    if not contribution:
        contribution = FamilyIntentionContribution(
            intention_id=intention.id,
            user_id=user_id,
            completed=payload.completed,
            private_note=payload.private_note,
        )
        db.add(contribution)
    else:
        contribution.completed = payload.completed
        contribution.private_note = payload.private_note
    db.commit()
    db.refresh(intention)
    return _intention_response(db, intention, user_id)


def update_family(
    db: Session, family_id: int, payload: FamilyUpdate, user_id: int
) -> Family:
    """Update family name/cover. Owner only."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_FAMILY)
    family = repo.get_family_by_id(db, family_id)
    if not family:
        raise FamilyNotFoundException()

    family = repo.update_family(
        db,
        family,
        name=payload.name,
        cover_icon=payload.cover_icon,
    )
    db.commit()
    db.refresh(family)
    return family


def delete_family(db: Session, family_id: int, user_id: int) -> None:
    """Soft delete a family. Owner only."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_FAMILY)
    family = repo.get_family_by_id(db, family_id)
    if not family:
        raise FamilyNotFoundException()

    repo.soft_delete_family(db, family)
    db.commit()


def archive_family(db: Session, family_id: int, user_id: int) -> None:
    """Archive a family. Owner only. Alias for soft delete."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_FAMILY)
    family = repo.get_family_by_id(db, family_id)
    if not family:
        raise FamilyNotFoundException()

    repo.soft_delete_family(db, family)
    db.commit()


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------


def list_members(
    db: Session, family_id: int, user_id: int
) -> list[FamilyMemberResponse]:
    """List family members."""
    _require_permission(db, family_id, user_id, Permission.VIEW_MEMBERS)
    members = repo.list_members(db, family_id)
    active_today = repo.member_ids_active_since(db, family_id, _utc_day_start())

    results = []
    for m in members:
        username = _get_username(db, m.user_id)
        results.append(
            FamilyMemberResponse(
                id=m.id,
                user_id=m.user_id,
                username=username,
                role=m.role,
                joined_at=m.joined_at,
                contributed_today=m.user_id in active_today,
            )
        )
    return results


def update_member_role(
    db: Session, family_id: int, member_id: int, payload: MemberRoleUpdate, user_id: int
) -> FamilyMember:
    """Change a member's role. Owner only."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_ROLES)

    member = repo.get_member_by_id(db, member_id)
    if not member or member.family_id != family_id:
        raise MemberNotFoundException()

    # Cannot change the owner's role
    if member.role == FamilyRole.OWNER:
        raise BusinessRuleException("Cannot change the owner's role")

    member = repo.update_member_role(db, member, payload.role)
    db.commit()
    db.refresh(member)

    _log_and_return(
        db,
        family_id=family_id,
        event_type=EventType.MEMBER_ROLE_CHANGED,
        actor_id=user_id,
        extra={"target_user_id": member.user_id, "new_role": payload.role.value},
    )

    return member


def remove_member(db: Session, family_id: int, member_id: int, user_id: int) -> None:
    """Remove a member from the family. Admin+ or self-removal."""
    target_member = repo.get_member_by_id(db, member_id)
    if not target_member or target_member.family_id != family_id:
        raise MemberNotFoundException()

    # Self-removal (leave) is allowed for any member
    if target_member.user_id == user_id:
        if target_member.role == FamilyRole.OWNER:
            raise BusinessRuleException(
                "Transfer ownership or delete the family before leaving"
            )
        repo.soft_delete_member(db, target_member)
        db.commit()
        _log_and_return(
            db,
            family_id=family_id,
            event_type=EventType.MEMBER_LEFT,
            actor_id=user_id,
        )
        return

    # Removing others requires MANAGE_MEMBERS permission
    _require_permission(db, family_id, user_id, Permission.MANAGE_MEMBERS)

    # Cannot remove the owner
    if target_member.role == FamilyRole.OWNER:
        raise BusinessRuleException("Cannot remove the owner")

    repo.soft_delete_member(db, target_member)
    db.commit()

    _log_and_return(
        db,
        family_id=family_id,
        event_type=EventType.MEMBER_LEFT,
        actor_id=user_id,
        extra={"removed_user_id": target_member.user_id},
    )


# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------


def create_invitation(
    db: Session,
    family_id: int,
    user_id: int,
    payload: InvitationCreate | None = None,
) -> tuple[FamilyInvitation, FamilyEvent]:
    """Create a new invitation for the family."""
    _require_permission(db, family_id, user_id, Permission.CREATE_INVITATION)

    invite_code = _generate_invite_code()
    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=7)

    invited_email = (
        str(payload.invited_email).strip().lower()
        if payload and payload.invited_email
        else None
    )
    invited_user_id = None
    if invited_email:
        from app.users.models import User

        target = db.query(User).filter(func.lower(User.email) == invited_email).first()
        invited_user_id = target.id if target else None
        if invited_user_id == user_id:
            raise BusinessRuleException("You cannot invite yourself")
        if invited_user_id and repo.get_member(db, family_id, invited_user_id):
            raise FamilyMembershipConflictException(
                "This person is already a member of the family"
            )
        if repo.get_pending_targeted_invitation(
            db,
            family_id=family_id,
            invited_user_id=invited_user_id,
            invited_email=invited_email,
        ):
            raise FamilyMembershipConflictException(
                "A pending invitation has already been sent to this person"
            )

    invitation = repo.create_invitation(
        db,
        family_id=family_id,
        invited_by=user_id,
        invite_code=invite_code,
        expires_at=expires_at,
        invited_user_id=invited_user_id,
        invited_email=invited_email,
    )
    db.commit()
    db.refresh(invitation)

    if invited_user_id:
        family = repo.get_family_by_id(db, family_id)
        if family:
            from app.notifications.event_handlers import on_invitation_created

            on_invitation_created(
                user_id=invited_user_id,
                family_id=family_id,
                family_name=family.name,
                invite_code=invite_code,
            )

    return invitation, FamilyEvent(
        event_type=EventType.INVITATION_ACCEPTED,
        family_id=family_id,
        actor_id=user_id,
    )


def list_invitations(
    db: Session, family_id: int, user_id: int
) -> list[FamilyInvitation]:
    """List pending invitations for the family."""
    _require_permission(db, family_id, user_id, Permission.VIEW_MEMBERS)
    repo.expire_pending_invitations(db, family_id)
    return repo.list_family_invitations(db, family_id, status=InvitationStatus.PENDING)


def list_incoming_invitations(db: Session, user_id: int) -> list[dict[str, Any]]:
    from app.users.models import User

    user = db.get(User, user_id)
    if not user:
        return []
    rows = repo.list_incoming_invitations(db, user_id=user_id, email=user.email)
    return [
        {
            "id": invitation.id,
            "family_id": invitation.family_id,
            "family_name": family_name,
            "invited_by": invitation.invited_by,
            "invited_user_id": invitation.invited_user_id,
            "invited_email": invitation.invited_email,
            "invite_code": invitation.invite_code,
            "status": invitation.status.value,
            "created_at": invitation.created_at.isoformat(),
            "expires_at": invitation.expires_at.isoformat(),
        }
        for invitation, family_name in rows
    ]


def _require_targeted_invitation_access(
    db: Session, invitation: FamilyInvitation, user_id: int
) -> None:
    """Prevent a copied targeted invite code being used by another account."""
    if invitation.invited_user_id is None and invitation.invited_email is None:
        return
    from app.users.models import User

    user = db.get(User, user_id)
    if not user or (
        invitation.invited_user_id != user_id
        and invitation.invited_email != user.email.strip().lower()
    ):
        raise FamilyPermissionDeniedException(
            "This invitation is addressed to another account"
        )


def accept_invitation_by_id(db: Session, invitation_id: int, user_id: int) -> Family:
    invitation = repo.get_invitation_by_id(db, invitation_id)
    if not invitation:
        raise InvitationNotFoundException()
    _require_targeted_invitation_access(db, invitation, user_id)
    return join_family(db, JoinRequest(invite_code=invitation.invite_code), user_id)


def decline_invitation_by_id(db: Session, invitation_id: int, user_id: int) -> None:
    invitation = repo.get_invitation_by_id(db, invitation_id)
    if not invitation:
        raise InvitationNotFoundException()
    _require_targeted_invitation_access(db, invitation, user_id)
    decline_invitation(db, invitation.invite_code, user_id)


def cancel_invitation(
    db: Session, family_id: int, invitation_id: int, user_id: int
) -> None:
    """Cancel a pending invitation."""
    invitation = repo.get_invitation_by_id(db, invitation_id)
    if not invitation or invitation.family_id != family_id:
        raise InvitationNotFoundException()
    if invitation.invited_by != user_id:
        _require_permission(db, family_id, user_id, Permission.CANCEL_INVITATION)
    if invitation.status != InvitationStatus.PENDING:
        raise InvitationExpiredException("Only pending invitations can be cancelled")

    repo.update_invitation_status(db, invitation, InvitationStatus.CANCELLED)
    db.commit()


def join_family(db: Session, payload: JoinRequest, user_id: int) -> Family:
    """Join a family using an invite code."""
    invite_code = payload.invite_code.strip().upper()
    invitation = repo.get_invitation_by_code(db, invite_code)
    if not invitation:
        family = repo.get_family_by_invite_code(db, invite_code)
        if not family:
            removed_family = repo.get_family_by_invite_code_including_deleted(
                db, invite_code
            )
            if removed_family:
                raise FamilyNotFoundException("This family is no longer available")
            raise InvalidInviteCodeException(
                "Invalid family code. Please check the code and try again."
            )

        existing = repo.get_member(db, family.id, user_id)
        if existing:
            raise FamilyMembershipConflictException()

        repo.add_or_reactivate_member(db, family_id=family.id, user_id=user_id)
        db.commit()

        ws_manager.send_family_event_threadsafe(
            family.id,
            {
                "event_type": "member.joined",
                "family_id": family.id,
                "actor_id": user_id,
            },
        )

        _log_and_return(
            db,
            family_id=family.id,
            event_type=EventType.MEMBER_JOINED,
            actor_id=user_id,
        )

        return family

    if invitation.status != InvitationStatus.PENDING:
        raise InvitationExpiredException("Invitation is no longer valid")

    _require_targeted_invitation_access(db, invitation, user_id)

    family = repo.get_family_by_id(db, invitation.family_id)
    if not family:
        raise FamilyNotFoundException("This family is no longer available")

    if invitation.expires_at < datetime.now(timezone.utc).replace(tzinfo=None):
        repo.update_invitation_status(db, invitation, InvitationStatus.EXPIRED)
        db.commit()
        raise InvitationExpiredException("Invitation has expired")

    # Check if already a member
    existing = repo.get_member(db, invitation.family_id, user_id)
    if existing:
        raise FamilyMembershipConflictException()

    # Add member
    repo.add_or_reactivate_member(db, family_id=invitation.family_id, user_id=user_id)
    repo.update_invitation_status(db, invitation, InvitationStatus.ACCEPTED)
    db.commit()

    # Sync service on the threadpool: schedule onto the main loop (see note in
    # create_family). asyncio.create_task() here would raise and 500 the join.
    ws_manager.send_family_event_threadsafe(
        invitation.family_id,
        {
            "event_type": "member.joined",
            "family_id": invitation.family_id,
            "actor_id": user_id,
        },
    )

    _log_and_return(
        db,
        family_id=invitation.family_id,
        event_type=EventType.MEMBER_JOINED,
        actor_id=user_id,
    )

    if invitation.invited_user_id is not None or invitation.invited_email is not None:
        from app.notifications.event_handlers import on_invitation_decision

        on_invitation_decision(
            user_id=invitation.invited_by,
            family_id=invitation.family_id,
            invite_code=invitation.invite_code,
            accepted=True,
        )

    return family


def accept_invitation(db: Session, invite_code: str, user_id: int) -> Family:
    """Accept an invitation by code (alias for join)."""
    return join_family(db, JoinRequest(invite_code=invite_code), user_id)


def decline_invitation(db: Session, invite_code: str, user_id: int) -> None:
    """Decline an invitation by code."""
    invitation = repo.get_invitation_by_code(db, invite_code)
    if not invitation:
        raise InvalidInviteCodeException()

    _require_targeted_invitation_access(db, invitation, user_id)

    if invitation.status != InvitationStatus.PENDING:
        raise InvitationExpiredException("Invitation is no longer valid")
    if invitation.expires_at < datetime.now(timezone.utc).replace(tzinfo=None):
        repo.update_invitation_status(db, invitation, InvitationStatus.EXPIRED)
        db.commit()
        raise InvitationExpiredException("Invitation has expired")

    repo.update_invitation_status(db, invitation, InvitationStatus.DECLINED)
    db.commit()

    _log_and_return(
        db,
        family_id=invitation.family_id,
        event_type=EventType.INVITATION_DECLINED,
        actor_id=user_id,
    )
    from app.notifications.event_handlers import on_invitation_decision

    on_invitation_decision(
        user_id=invitation.invited_by,
        family_id=invitation.family_id,
        invite_code=invitation.invite_code,
        accepted=False,
    )
    return None


# ---------------------------------------------------------------------------
# Goals
# ---------------------------------------------------------------------------


def list_goals(
    db: Session, family_id: int, user_id: int, include_archived: bool = False
) -> list[FamilyGoalResponse]:
    """List family goals."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)
    goals = repo.list_family_goals(db, family_id, include_archived=include_archived)

    results = []
    for g in goals:
        progress = (g.acts_done / g.acts_target) if g.acts_target > 0 else 0.0
        results.append(
            FamilyGoalResponse(
                id=g.id,
                title=g.title,
                subtitle=g.subtitle,
                progress=round(progress, 4),
                acts_done=g.acts_done,
                acts_target=g.acts_target,
                is_archived=g.is_archived,
                completed_at=g.completed_at,
                created_by=g.created_by,
                created_at=g.created_at,
            )
        )
    return results


def create_goal(
    db: Session, family_id: int, payload: GoalCreate, user_id: int
) -> FamilyGoal:
    """Create a new family goal."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)

    goal = repo.create_goal(
        db,
        family_id=family_id,
        created_by=user_id,
        title=payload.title,
        subtitle=payload.subtitle,
        acts_target=payload.acts_target,
    )
    db.commit()
    db.refresh(goal)

    _log_and_return(
        db,
        family_id=family_id,
        event_type=EventType.GOAL_CREATED,
        actor_id=user_id,
        extra={"goal_id": goal.id, "title": payload.title},
    )

    return goal


def update_goal(
    db: Session, family_id: int, goal_id: int, payload: GoalUpdate, user_id: int
) -> FamilyGoal:
    """Update a goal. Owner/Admin can update any goal; Member can update own."""
    goal = repo.get_goal_by_id(db, goal_id)
    if not goal or goal.family_id != family_id:
        raise GoalNotFoundException()

    # Check permission
    member = _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)
    if member.role == FamilyRole.MEMBER and goal.created_by != user_id:
        raise FamilyPermissionDeniedException("Cannot update another member's goal")

    goal = repo.update_goal(
        db,
        goal,
        title=payload.title,
        subtitle=payload.subtitle,
        acts_target=payload.acts_target,
        acts_done=payload.acts_done,
    )
    db.commit()
    db.refresh(goal)
    return goal


def complete_goal(
    db: Session, family_id: int, goal_id: int, user_id: int
) -> FamilyGoal:
    """Mark a goal as completed."""
    goal = repo.get_goal_by_id(db, goal_id)
    if not goal or goal.family_id != family_id:
        raise GoalNotFoundException()

    _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)

    if goal.completed_at:
        raise GoalAlreadyCompletedException()

    goal = repo.complete_goal(db, goal)
    db.commit()
    db.refresh(goal)

    _log_and_return(
        db,
        family_id=family_id,
        event_type=EventType.GOAL_COMPLETED,
        actor_id=user_id,
        extra={"goal_id": goal.id, "title": goal.title},
    )

    # Notify other family members of the completed goal
    _notify_family_members(db, family_id, user_id, "goal_completed")

    return goal


def archive_goal(db: Session, family_id: int, goal_id: int, user_id: int) -> FamilyGoal:
    """Archive a goal."""
    goal = repo.get_goal_by_id(db, goal_id)
    if not goal or goal.family_id != family_id:
        raise GoalNotFoundException()

    member = _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)
    if member.role == FamilyRole.MEMBER and goal.created_by != user_id:
        raise FamilyPermissionDeniedException("Cannot archive another member's goal")

    goal = repo.archive_goal(db, goal)
    db.commit()
    db.refresh(goal)
    return goal


def delete_goal(db: Session, family_id: int, goal_id: int, user_id: int) -> None:
    """Soft-delete a goal."""
    goal = repo.get_goal_by_id(db, goal_id)
    if not goal or goal.family_id != family_id:
        raise GoalNotFoundException()

    member = _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)
    if member.role == FamilyRole.MEMBER and goal.created_by != user_id:
        raise FamilyPermissionDeniedException("Cannot delete another member's goal")

    repo.soft_delete_goal(db, goal)
    db.commit()


# ---------------------------------------------------------------------------
# Milestones
# ---------------------------------------------------------------------------


def list_milestones(
    db: Session, family_id: int, goal_id: int, user_id: int
) -> list[FamilyGoalMilestoneResponse]:
    """List milestones for a family goal."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)
    goal = repo.get_goal_by_id(db, goal_id)
    if not goal or goal.family_id != family_id:
        raise GoalNotFoundException()

    milestones = repo.list_milestones(db, goal_id)
    return [
        FamilyGoalMilestoneResponse(
            id=m.id,
            goal_id=m.goal_id,
            title=m.title,
            description=m.description,
            target_value=m.target_value,
            current_value=m.current_value,
            is_achieved=m.is_achieved,
            achieved_at=m.achieved_at,
            sort_order=m.sort_order,
            created_at=m.created_at,
        )
        for m in milestones
    ]


def create_milestone(
    db: Session,
    family_id: int,
    goal_id: int,
    payload: FamilyGoalMilestoneCreate,
    user_id: int,
) -> FamilyGoalMilestone:
    """Create a milestone for a family goal."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)
    goal = repo.get_goal_by_id(db, goal_id)
    if not goal or goal.family_id != family_id:
        raise GoalNotFoundException()

    milestone = repo.create_milestone(
        db,
        goal_id=goal_id,
        title=payload.title,
        description=payload.description,
        target_value=payload.target_value,
        sort_order=payload.sort_order,
    )
    db.commit()
    db.refresh(milestone)
    return milestone


def update_milestone(
    db: Session,
    family_id: int,
    goal_id: int,
    milestone_id: int,
    payload: FamilyGoalMilestoneUpdate,
    user_id: int,
) -> FamilyGoalMilestone:
    """Update a milestone."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)
    goal = repo.get_goal_by_id(db, goal_id)
    if not goal or goal.family_id != family_id:
        raise GoalNotFoundException()

    milestone = repo.get_milestone_by_id(db, milestone_id)
    if not milestone or milestone.goal_id != goal_id:
        raise MilestoneNotFoundException()

    milestone = repo.update_milestone(
        db,
        milestone,
        title=payload.title,
        description=payload.description,
        target_value=payload.target_value,
        current_value=payload.current_value,
        sort_order=payload.sort_order,
    )
    db.commit()
    db.refresh(milestone)
    return milestone


def achieve_milestone(
    db: Session, family_id: int, goal_id: int, milestone_id: int, user_id: int
) -> FamilyGoalMilestone:
    """Mark a milestone as achieved."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)
    goal = repo.get_goal_by_id(db, goal_id)
    if not goal or goal.family_id != family_id:
        raise GoalNotFoundException()

    milestone = repo.get_milestone_by_id(db, milestone_id)
    if not milestone or milestone.goal_id != goal_id:
        raise MilestoneNotFoundException()

    if milestone.is_achieved:
        raise BusinessRuleException("Milestone is already achieved")

    milestone = repo.achieve_milestone(db, milestone)
    db.commit()
    db.refresh(milestone)
    return milestone


def delete_milestone(
    db: Session, family_id: int, goal_id: int, milestone_id: int, user_id: int
) -> None:
    """Soft-delete a milestone."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)
    goal = repo.get_goal_by_id(db, goal_id)
    if not goal or goal.family_id != family_id:
        raise GoalNotFoundException()

    milestone = repo.get_milestone_by_id(db, milestone_id)
    if not milestone or milestone.goal_id != goal_id:
        raise MilestoneNotFoundException()

    repo.soft_delete_milestone(db, milestone)
    db.commit()


# ---------------------------------------------------------------------------
# Prayer Requests
# ---------------------------------------------------------------------------


def list_prayer_requests(
    db: Session,
    family_id: int,
    user_id: int,
    include_answered: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[PrayerRequestResponse], int]:
    """List prayer requests for the family."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)

    prayers, total = repo.list_prayer_requests(
        db, family_id, include_answered=include_answered, limit=limit, offset=offset
    )

    results = []
    for p in prayers:
        author_name = _get_username(db, p.author_id)
        response_counts = repo.get_prayer_response_counts(db, p.id)
        results.append(
            PrayerRequestResponse(
                id=p.id,
                family_id=p.family_id,
                author_id=p.author_id,
                author_name=author_name,
                text=p.text,
                is_answered=p.is_answered,
                is_private=p.is_private,
                response_counts=response_counts,
                comment_counts={"total": repo.get_prayer_comment_count(db, p.id)},
                created_at=p.created_at,
            )
        )

    return results, total


def create_prayer_request(
    db: Session, family_id: int, payload: PrayerRequestCreate, user_id: int
) -> PrayerRequest:
    """Create a prayer request."""
    _require_permission(db, family_id, user_id, Permission.CREATE_PRAYER)

    prayer = repo.create_prayer_request(
        db,
        family_id=family_id,
        author_id=user_id,
        text=payload.text,
        is_private=payload.is_private,
    )
    db.commit()
    db.refresh(prayer)

    _log_and_return(
        db,
        family_id=family_id,
        event_type=EventType.PRAYER_REQUEST_CREATED,
        actor_id=user_id,
    )

    # Notify other family members of the new prayer request
    _notify_family_members(
        db, family_id, user_id, "prayer_request", event_key=f"prayer:{prayer.id}"
    )

    return prayer


def respond_to_prayer(
    db: Session, family_id: int, prayer_id: int, payload: PrayerRespond, user_id: int
) -> dict[str, int]:
    """Add a response to a prayer request."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)

    prayer = repo.get_prayer_request_by_id(db, prayer_id)
    if not prayer or prayer.family_id != family_id:
        raise PrayerRequestNotFoundException()

    repo.add_prayer_response(
        db,
        prayer_request_id=prayer_id,
        user_id=user_id,
        response_type=payload.response_type.value,
    )
    db.commit()

    if prayer.author_id != user_id:
        from app.notifications.event_handlers import on_prayer_reply

        on_prayer_reply(
            user_id=prayer.author_id,
            family_id=family_id,
            actor_name=_get_username(db, user_id),
            prayer_id=prayer_id,
        )

    return repo.get_prayer_response_counts(db, prayer_id)


def list_prayer_comments(
    db: Session,
    family_id: int,
    prayer_id: int,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[PrayerCommentResponse], int]:
    """List comments for a prayer request."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)

    prayer = repo.get_prayer_request_by_id(db, prayer_id)
    if not prayer or prayer.family_id != family_id:
        raise PrayerRequestNotFoundException()

    comments, total = repo.list_prayer_comments(
        db, prayer_id, limit=limit, offset=offset
    )

    results = []
    for c in comments:
        author_name = _get_username(db, c.author_id)
        results.append(
            PrayerCommentResponse(
                id=c.id,
                prayer_request_id=c.prayer_request_id,
                author_id=c.author_id,
                author_name=author_name,
                text=c.text,
                created_at=c.created_at,
            )
        )

    return results, total


def create_prayer_comment(
    db: Session,
    family_id: int,
    prayer_id: int,
    payload: PrayerCommentCreate,
    user_id: int,
) -> PrayerComment:
    """Add a comment to a prayer request."""
    _require_permission(db, family_id, user_id, Permission.CREATE_PRAYER)

    prayer = repo.get_prayer_request_by_id(db, prayer_id)
    if not prayer or prayer.family_id != family_id:
        raise PrayerRequestNotFoundException()

    comment = repo.create_prayer_comment(
        db,
        prayer_request_id=prayer_id,
        author_id=user_id,
        text=payload.text,
    )
    db.commit()
    db.refresh(comment)

    if prayer.author_id != user_id:
        from app.notifications.event_handlers import on_prayer_reply

        on_prayer_reply(
            user_id=prayer.author_id,
            family_id=family_id,
            actor_name=_get_username(db, user_id),
            prayer_id=prayer_id,
            kind="comment",
        )

    return comment


def update_prayer_comment(
    db: Session,
    family_id: int,
    prayer_id: int,
    comment_id: int,
    payload: PrayerCommentCreate,
    user_id: int,
) -> PrayerComment | None:
    """Edit a comment. Author only."""
    _require_permission(db, family_id, user_id, Permission.CREATE_PRAYER)

    comment = repo.get_prayer_comment_by_id(db, comment_id)
    if not comment or comment.prayer_request_id != prayer_id:
        raise PrayerRequestNotFoundException()

    if comment.author_id != user_id:
        raise FamilyPermissionDeniedException("Only the author can edit this comment")

    comment = repo.update_prayer_comment(db, comment, payload.text)
    db.commit()
    db.refresh(comment)

    return comment


def delete_prayer_comment(
    db: Session, family_id: int, prayer_id: int, comment_id: int, user_id: int
) -> None:
    """Delete a comment. Author only."""
    _require_permission(db, family_id, user_id, Permission.CREATE_PRAYER)

    comment = repo.get_prayer_comment_by_id(db, comment_id)
    if not comment or comment.prayer_request_id != prayer_id:
        raise PrayerRequestNotFoundException()

    if comment.author_id != user_id:
        raise FamilyPermissionDeniedException("Only the author can delete this comment")

    repo.soft_delete_prayer_comment(db, comment)
    db.commit()


def answer_prayer(
    db: Session, family_id: int, prayer_id: int, user_id: int
) -> PrayerRequest:
    """Mark a prayer request as answered. Author only."""
    _require_permission(db, family_id, user_id, Permission.ANSWER_PRAYER)

    prayer = repo.get_prayer_request_by_id(db, prayer_id)
    if not prayer or prayer.family_id != family_id:
        raise PrayerRequestNotFoundException()

    if prayer.author_id != user_id:
        raise FamilyPermissionDeniedException(
            "Only the author can mark a prayer as answered"
        )

    prayer = repo.mark_prayer_answered(db, prayer)
    db.commit()
    db.refresh(prayer)

    _log_and_return(
        db,
        family_id=family_id,
        event_type=EventType.PRAYER_REQUEST_ANSWERED,
        actor_id=user_id,
    )

    return prayer


# ---------------------------------------------------------------------------
# Reflections
# ---------------------------------------------------------------------------


def list_reflections(
    db: Session,
    family_id: int,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[ReflectionResponse], int]:
    """List family reflections."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)

    reflections, total = repo.list_reflections(
        db, family_id, limit=limit, offset=offset
    )

    results = []
    for r in reflections:
        author_name = _get_username(db, r.author_id)
        encouragement_counts = repo.get_encouragement_counts(db, r.id)
        _, comment_total = repo.list_reflection_comments(db, r.id, limit=1)
        results.append(
            ReflectionResponse(
                id=r.id,
                family_id=r.family_id,
                author_id=r.author_id,
                author_name=author_name,
                text=r.text,
                encouragement_counts=encouragement_counts,
                comment_counts={"total": comment_total},
                created_at=r.created_at,
            )
        )

    return results, total


def create_reflection(
    db: Session, family_id: int, payload: ReflectionCreate, user_id: int
) -> FamilyReflection:
    """Create a family reflection."""
    _require_permission(db, family_id, user_id, Permission.CREATE_REFLECTION)

    reflection = repo.create_reflection(
        db,
        family_id=family_id,
        author_id=user_id,
        text=payload.text,
    )
    db.commit()
    db.refresh(reflection)

    _log_and_return(
        db,
        family_id=family_id,
        event_type=EventType.REFLECTION_SHARED,
        actor_id=user_id,
    )

    # Sync service on the threadpool: schedule onto the main loop (see note in
    # create_family). asyncio.create_task() here raises "no running event loop"
    # and 500s the request — this was the reported production crash.
    ws_manager.send_family_event_threadsafe(
        family_id,
        {
            "event_type": "reflection.shared",
            "family_id": family_id,
            "actor_id": user_id,
        },
    )

    # Notify other family members of the new reflection
    _notify_family_members(db, family_id, user_id, "reflection")

    return reflection


def update_reflection(
    db: Session,
    family_id: int,
    reflection_id: int,
    payload: ReflectionCreate,
    user_id: int,
) -> FamilyReflection:
    """Edit a reflection's text. Author only."""
    reflection = repo.get_reflection_by_id(db, reflection_id)
    if not reflection or reflection.family_id != family_id:
        raise ReflectionNotFoundException()

    if reflection.author_id != user_id:
        raise FamilyPermissionDeniedException(
            "Only the author can edit this reflection"
        )

    reflection = repo.update_reflection(db, reflection, payload.text)
    db.commit()
    db.refresh(reflection)
    return reflection


def delete_reflection(
    db: Session, family_id: int, reflection_id: int, user_id: int
) -> None:
    """Soft-delete a reflection. Author only."""
    reflection = repo.get_reflection_by_id(db, reflection_id)
    if not reflection or reflection.family_id != family_id:
        raise ReflectionNotFoundException()

    if reflection.author_id != user_id:
        _require_permission(db, family_id, user_id, Permission.MANAGE_GOALS)

    repo.soft_delete_reflection(db, reflection)
    db.commit()


def encourage_reflection(
    db: Session,
    family_id: int,
    reflection_id: int,
    payload: ReflectionEncourage,
    user_id: int,
) -> dict[str, int]:
    """Add encouragement to a reflection."""
    allowed = {"barakallahu_feek", "may_allah_accept"}
    if payload.encouragement_type.value not in allowed:
        raise BusinessRuleException(
            "Only Barakallahu feek and May Allah accept it are supported"
        )
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)

    reflection = repo.get_reflection_by_id(db, reflection_id)
    if not reflection or reflection.family_id != family_id:
        raise ReflectionNotFoundException()

    repo.add_encouragement(
        db,
        reflection_id=reflection_id,
        user_id=user_id,
        encouragement_type=payload.encouragement_type.value,
    )
    db.commit()

    return repo.get_encouragement_counts(db, reflection_id)


def list_reflection_comments(
    db: Session,
    family_id: int,
    reflection_id: int,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[ReflectionCommentResponse], int]:
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)
    reflection = repo.get_reflection_by_id(db, reflection_id)
    if not reflection or reflection.family_id != family_id:
        raise ReflectionNotFoundException()
    comments, total = repo.list_reflection_comments(
        db, reflection_id, limit=limit, offset=offset
    )
    return [
        ReflectionCommentResponse(
            id=comment.id,
            reflection_id=comment.reflection_id,
            author_id=comment.author_id,
            author_name=_get_username(db, comment.author_id),
            text=comment.text,
            created_at=comment.created_at,
        )
        for comment in comments
    ], total


def create_reflection_comment(
    db: Session,
    family_id: int,
    reflection_id: int,
    payload: ReflectionCommentCreate,
    user_id: int,
) -> FamilyReflectionComment:
    _require_permission(db, family_id, user_id, Permission.CREATE_REFLECTION)
    reflection = repo.get_reflection_by_id(db, reflection_id)
    if not reflection or reflection.family_id != family_id:
        raise ReflectionNotFoundException()
    comment = repo.create_reflection_comment(
        db, reflection_id=reflection_id, author_id=user_id, text=payload.text.strip()
    )
    db.commit()
    db.refresh(comment)
    return comment


def delete_reflection_comment(
    db: Session, family_id: int, reflection_id: int, comment_id: int, user_id: int
) -> None:
    _require_permission(db, family_id, user_id, Permission.CREATE_REFLECTION)
    comment = db.get(FamilyReflectionComment, comment_id)
    if (
        not comment
        or comment.reflection_id != reflection_id
        or not repo.get_reflection_by_id(db, reflection_id)
    ):
        raise ReflectionNotFoundException("Reflection comment not found")
    if comment.author_id != user_id:
        raise FamilyPermissionDeniedException("Only the author can delete this comment")
    repo.soft_delete_reflection_comment(db, comment)
    db.commit()


# ---------------------------------------------------------------------------
# Activity
# ---------------------------------------------------------------------------


def list_activities(
    db: Session,
    family_id: int,
    user_id: int,
    limit: int = 20,
    cursor: str | None = None,
) -> ActivityPage:
    """List family activity timeline with cursor-based pagination."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)

    activities, next_cursor = repo.list_activities(
        db, family_id, limit=limit, cursor=cursor
    )

    results = []
    for a in activities:
        actor_name = _get_username(db, a.actor_id) if a.actor_id else None
        results.append(
            ActivityResponse(
                id=a.id,
                actor_id=a.actor_id,
                actor_name=actor_name,
                event_type=a.event_type,
                extra=a.extra,
                created_at=a.created_at,
            )
        )

    return ActivityPage(
        data=results,
        meta=Meta(
            next_cursor=next_cursor,
            has_more=next_cursor is not None,
        ),
    )


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def get_settings(db: Session, family_id: int, user_id: int) -> FamilySettings:
    """Get family settings."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)

    settings = repo.get_settings(db, family_id)
    if not settings:
        raise SettingsNotFoundException()

    return settings


def update_settings(
    db: Session, family_id: int, payload: SettingsUpdate, user_id: int
) -> FamilySettings:
    """Update family settings. Admin+ only."""
    _require_permission(db, family_id, user_id, Permission.MANAGE_SETTINGS)

    settings = repo.get_settings(db, family_id)
    if not settings:
        raise SettingsNotFoundException()

    settings = repo.update_settings(
        db,
        settings,
        notification_preferences=payload.notification_preferences,
    )
    db.commit()
    db.refresh(settings)
    return settings


# ---------------------------------------------------------------------------
# Legacy / Frontend compatibility endpoints
# ---------------------------------------------------------------------------


def leave_family(db: Session, family_id: int, user_id: int) -> None:
    """Self-removal (leave). Reuses remove_member with member_id == user_id."""
    member = repo.get_member(db, family_id, user_id)
    if not member:
        raise MemberNotFoundException()
    remove_member(db, family_id, member.id, user_id)


def get_leaderboard(
    db: Session, family_id: int, user_id: int, limit: int = 10
) -> list[dict]:
    """Return a simple family leaderboard. Frontend compatibility endpoint."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)
    members = repo.list_members(db, family_id)
    member_user_ids = [m.user_id for m in members if m.user_id]

    if not member_user_ids:
        return []

    stats = (
        db.query(
            SadaqahLog.user_id,
            func.count(SadaqahLog.id).label("contribution_count"),
            func.coalesce(func.sum(SadaqahLog.stars_earned), 0).label("stars_earned"),
        )
        .filter(SadaqahLog.user_id.in_(member_user_ids))
        .group_by(SadaqahLog.user_id)
        .all()
    )

    stats_map = {
        row.user_id: (row.contribution_count, row.stars_earned) for row in stats
    }

    results = []
    for m in members:
        from app.users.models import User

        member_user = db.get(User, m.user_id)
        if not member_user:
            continue
        contribution_count, stars_earned = stats_map.get(m.user_id, (0, 0))
        results.append(
            {
                "user_id": m.user_id,
                "username": member_user.username,
                "contribution_count": contribution_count,
                "stars_earned": stars_earned,
            }
        )
    results.sort(
        key=lambda x: (x["contribution_count"], x["stars_earned"]), reverse=True
    )
    return results[:limit]


def get_top_contributor(db: Session, family_id: int, user_id: int) -> dict | None:
    """Return the top contributor for a family. Frontend compatibility endpoint."""
    _require_permission(db, family_id, user_id, Permission.VIEW_ACTIVITY)
    members = repo.list_members(db, family_id)
    member_user_ids = [m.user_id for m in members if m.user_id]

    if not member_user_ids:
        return None

    top = (
        db.query(
            SadaqahLog.user_id,
            func.count(SadaqahLog.id).label("contribution_count"),
            func.coalesce(func.sum(SadaqahLog.stars_earned), 0).label("stars_earned"),
        )
        .filter(SadaqahLog.user_id.in_(member_user_ids))
        .group_by(SadaqahLog.user_id)
        .order_by(
            func.count(SadaqahLog.id).desc(), func.sum(SadaqahLog.stars_earned).desc()
        )
        .first()
    )

    if not top:
        for m in members:
            from app.users.models import User

            member_user = db.get(User, m.user_id)
            if member_user:
                return {
                    "user_id": m.user_id,
                    "username": member_user.username,
                    "contribution_count": 0,
                    "stars_earned": 0,
                }
        return None

    from app.users.models import User

    member_user = db.get(User, top.user_id)
    if not member_user:
        return None

    return {
        "user_id": top.user_id,
        "username": member_user.username,
        "contribution_count": top.contribution_count,
        "stars_earned": top.stars_earned,
    }


def add_family_act(
    db: Session,
    family_id: int,
    user_id: int,
    act_type: str = "sadaqah",
    note: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Add an act to the family jar. Increments the active goal's acts_done
    and logs the activity on the timeline."""
    _require_permission(db, family_id, user_id, Permission.CREATE_PRAYER)
    family = repo.get_family_by_id(db, family_id)
    if not family:
        raise FamilyNotFoundException()

    if request_id:
        existing = repo.get_family_activity_by_request_id(db, request_id)
        if existing:
            goals = repo.list_family_goals(db, family_id)
            active_goal = None
            for g in goals:
                if not g.is_archived and not g.completed_at:
                    active_goal = g
                    break
            if active_goal is None and goals:
                active_goal = goals[0]
            if active_goal is not None:
                return {
                    "goal_id": active_goal.id,
                    "title": active_goal.title,
                    "acts_done": active_goal.acts_done,
                    "acts_target": active_goal.acts_target,
                    "progress": round(
                        active_goal.acts_done / active_goal.acts_target, 4
                    )
                    if active_goal.acts_target > 0
                    else 0.0,
                }

    goals = repo.list_family_goals(db, family_id)
    if not goals:
        raise GoalNotFoundException("No active goals for this family")

    active_goal = None
    for g in goals:
        if not g.is_archived and not g.completed_at:
            active_goal = g
            break

    if active_goal is None:
        active_goal = goals[0]

    repo.increment_goal_acts_done(db, active_goal)
    repo.log_activity(
        db,
        family_id=family_id,
        event_type=EventType.ACT_ADDED,
        actor_id=user_id,
        extra={
            "act_type": act_type,
            "goal_id": active_goal.id,
            **({"note": note} if note else {}),
        },
        request_id=request_id,
    )
    db.commit()

    # Sync service on the threadpool: schedule onto the main loop (see note in
    # create_family). asyncio.create_task() here would raise and 500 the add.
    ws_manager.send_family_event_threadsafe(
        family_id,
        {"event_type": "act.added", "family_id": family_id, "actor_id": user_id},
    )

    return {
        "goal_id": active_goal.id,
        "title": active_goal.title,
        "acts_done": active_goal.acts_done,
        "acts_target": active_goal.acts_target,
        "progress": round(active_goal.acts_done / active_goal.acts_target, 4)
        if active_goal.acts_target > 0
        else 0.0,
    }
