from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..constants import CONTRIBUTOR_ROLES, ROLE_LABELS, ROLE_RANK, Role, UserStatus
from ..models import LoginAttempt, Setting, User
from ..models import Assignment
from ..security import PLACEHOLDER_PASSWORDS, WeakPasswordError, hash_password, validate_new_password, verify_password
from ..util import utcnow

PASSWORD_KEY = "access_password_hash"


class UserError(Exception):
    pass


def get_user(session: Session, telegram_id: int) -> User | None:
    return session.get(User, telegram_id)


def touch_profile(user: User, name: str, username: str | None) -> None:
    if name and user.name != name:
        user.name = name
    if username != user.username:
        user.username = username


def ensure_super_admin(session: Session, telegram_id: int, name: str, username: str | None) -> User:
    user = session.get(User, telegram_id)
    if user is None:
        user = User(telegram_id=telegram_id, name=name, username=username, role=Role.SUPER_ADMIN, status=UserStatus.ACTIVE)
        session.add(user)
    else:
        user.role = Role.SUPER_ADMIN
        user.status = UserStatus.ACTIVE
        touch_profile(user, name, username)
    session.flush()
    return user


def reconcile_super_admin(session: Session, super_admin_id: int) -> list[int]:
    """Only the configured Telegram ID may hold SUPER_ADMIN; demote any other row (returns their ids)."""
    demoted: list[int] = []
    for user in session.scalars(select(User).where(User.role == Role.SUPER_ADMIN)):
        if user.telegram_id != super_admin_id:
            user.role = Role.TEAM_LEAD
            demoted.append(user.telegram_id)
    session.flush()
    return demoted


def register_designer(session: Session, telegram_id: int, name: str, username: str | None) -> User:
    existing = session.get(User, telegram_id)
    if existing is not None:
        if existing.status == UserStatus.REVOKED:
            raise UserError("This account has been revoked and cannot re-register.")
        touch_profile(existing, name, username)
        return existing
    user = User(telegram_id=telegram_id, name=name, username=username, role=Role.DESIGNER, status=UserStatus.ACTIVE)
    session.add(user)
    session.flush()
    return user


MAX_TELEGRAM_USER_ID = 2**52  # the Bot API documents user ids as having at most 52 significant bits
MAX_ADDED_NAME_LENGTH = 128


def add_user(session: Session, telegram_id: int, name: str, super_admin_id: int) -> User:
    """Add a person by Telegram ID without the access password (Super Admin only). They start as a Designer.

    The name is a placeholder until they first message the bot, when their Telegram name replaces it.
    """
    if not 0 < telegram_id < MAX_TELEGRAM_USER_ID:
        raise UserError("That isn't a person's Telegram ID. It should be a positive number like 123456789 (group IDs start with a minus sign).")
    if telegram_id == super_admin_id:
        raise UserError("That is the Super Admin's own Telegram ID.")
    name = " ".join(name.split())
    if not name:
        raise UserError("Add a name after the ID, e.g. 123456789 Sarah Lim.")
    if len(name) > MAX_ADDED_NAME_LENGTH:
        raise UserError(f"That name is too long (at most {MAX_ADDED_NAME_LENGTH} characters).")
    existing = session.get(User, telegram_id)
    if existing is not None:
        if existing.status == UserStatus.REVOKED:
            raise UserError(f"{existing.display_name} is already in the list but revoked. Open them in /users and tap Restore access.")
        raise UserError(f"{existing.display_name} is already registered as {ROLE_LABELS[existing.role]}.")
    user = User(telegram_id=telegram_id, name=name, username=None, role=Role.DESIGNER, status=UserStatus.ACTIVE)
    session.add(user)
    # A person locked out by wrong passwords would otherwise stay locked although they no longer need one.
    clear_login_attempts(session, telegram_id)
    session.flush()
    return user


def list_users(session: Session) -> list[User]:
    users = session.scalars(select(User)).all()
    return sorted(users, key=lambda u: (-ROLE_RANK[u.role], u.status != UserStatus.ACTIVE, u.display_name.lower()))


def list_active_users(session: Session) -> list[User]:
    return [u for u in list_users(session) if u.status == UserStatus.ACTIVE]


def list_assignable_users(session: Session) -> list[User]:
    """Active users who upload assets (Lights are view-only and never assigned)."""
    return [u for u in list_active_users(session) if u.role in CONTRIBUTOR_ROLES]


def set_role(session: Session, telegram_id: int, role: Role, super_admin_id: int) -> User:
    user = session.get(User, telegram_id)
    if user is None:
        raise UserError("User not found.")
    if telegram_id == super_admin_id or user.role == Role.SUPER_ADMIN:
        raise UserError("The Super Admin role is fixed and cannot be changed.")
    if role == Role.SUPER_ADMIN:
        raise UserError("Only the configured Super Admin can hold that role.")
    was_lead = user.role == Role.TEAM_LEAD
    user.role = role
    if role not in CONTRIBUTOR_ROLES:
        _drop_assignments(session, telegram_id)  # a view-only role is never responsible for uploads
    if was_lead and role != Role.TEAM_LEAD:
        from .projects import release_led_projects  # local import: projects depends on users

        release_led_projects(session, telegram_id)
    session.flush()
    return user


def _drop_assignments(session: Session, telegram_id: int) -> int:
    rows = session.scalars(select(Assignment).where(Assignment.user_id == telegram_id)).all()
    for row in rows:
        if row.project is not None and row in row.project.assignments:
            row.project.assignments.remove(row)  # keep already-loaded objects consistent
        session.delete(row)
    return len(rows)


def revoke_user(session: Session, telegram_id: int, super_admin_id: int) -> User:
    user = session.get(User, telegram_id)
    if user is None:
        raise UserError("User not found.")
    if telegram_id == super_admin_id or user.role == Role.SUPER_ADMIN:
        raise UserError("The Super Admin cannot be revoked.")
    user.status = UserStatus.REVOKED
    _drop_assignments(session, telegram_id)  # revocation ends every responsibility and every mention
    from .projects import release_led_projects  # local import: projects depends on users

    release_led_projects(session, telegram_id)
    session.flush()
    return user


def restore_user(session: Session, telegram_id: int) -> User:
    user = session.get(User, telegram_id)
    if user is None:
        raise UserError("User not found.")
    user.status = UserStatus.ACTIVE
    session.flush()
    return user


# ----------------------------------------------------------------------------------------
# Access password
# ----------------------------------------------------------------------------------------


def get_password_hash(session: Session) -> str | None:
    row = session.get(Setting, PASSWORD_KEY)
    return row.value if row and row.value else None


def seed_password_if_missing(session: Session, initial_password: str) -> bool:
    if get_password_hash(session):
        return False
    if not initial_password:
        raise UserError("No access password is set. Provide INITIAL_ACCESS_PASSWORD in .env for the first run.")
    try:
        validate_new_password(initial_password)
    except WeakPasswordError as exc:
        raise UserError(f"INITIAL_ACCESS_PASSWORD is not acceptable: {exc}") from exc
    session.merge(Setting(key=PASSWORD_KEY, value=hash_password(initial_password)))
    session.flush()
    return True


def placeholder_password_in_use(session: Session) -> bool:
    """True when the stored access password is one of the well-known placeholders (refuse to run)."""
    stored = get_password_hash(session)
    return any(verify_password(candidate, stored) for candidate in PLACEHOLDER_PASSWORDS)


def set_access_password(session: Session, new_password: str) -> None:
    try:
        validate_new_password(new_password)
    except WeakPasswordError as exc:
        raise UserError(str(exc)) from exc
    session.merge(Setting(key=PASSWORD_KEY, value=hash_password(new_password)))
    session.flush()


def verify_access_password(session: Session, password: str) -> bool:
    return verify_password(password, get_password_hash(session))


# ----------------------------------------------------------------------------------------
# Brute-force lockout
# ----------------------------------------------------------------------------------------


def lock_remaining_seconds(session: Session, telegram_id: int) -> int:
    row = session.get(LoginAttempt, telegram_id)
    if row is None or row.locked_until is None:
        return 0
    remaining = (row.locked_until - utcnow()).total_seconds()
    return int(remaining) + 1 if remaining > 0 else 0


def record_failed_login(session: Session, telegram_id: int, max_failures: int, lockout_minutes: int) -> tuple[int, int]:
    """Record a failure; return (failures so far, lock seconds if now locked else 0)."""
    now = utcnow()
    row = session.get(LoginAttempt, telegram_id)
    if row is None:
        row = LoginAttempt(telegram_id=telegram_id, failed_count=0)
        session.add(row)
    if row.locked_until and row.locked_until <= now:
        row.failed_count = 0
        row.locked_until = None
    row.failed_count += 1
    row.last_attempt_at = now
    lock_seconds = 0
    if row.failed_count >= max_failures:
        row.locked_until = now + timedelta(minutes=lockout_minutes)
        row.failed_count = 0
        lock_seconds = lockout_minutes * 60
    session.flush()
    return row.failed_count, lock_seconds


def clear_login_attempts(session: Session, telegram_id: int) -> None:
    row = session.get(LoginAttempt, telegram_id)
    if row is not None:
        session.delete(row)
        session.flush()
