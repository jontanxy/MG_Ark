from __future__ import annotations

import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from ...constants import ROLE_LABELS, Role, UserStatus
from ...db import session_scope
from ...models import User
from ...services import groups as group_service
from ...services import projects as project_service
from ...services import users as user_service
from ...util import esc, fmt_dt
from ..access import clear_prompt, parse_enum, parse_int, require, safe_edit, set_prompt, settings_of
from ..commands import apply_user_commands
from ..keyboards import (
    confirm_revoke_group_keyboard,
    groups_list_keyboard,
    user_card_keyboard,
    users_list_keyboard,
)

log = logging.getLogger(__name__)


def _users_text(users: list[User]) -> str:
    active = sum(1 for u in users if u.status == UserStatus.ACTIVE)
    return (
        f"👥 <b>Authorised users</b> — {active} active, {len(users) - active} revoked\n\n"
        "Tap a user to manage them, or ➕ Add user to add someone by Telegram ID."
    )


def _user_card(user: User, context: ContextTypes.DEFAULT_TYPE) -> str:
    tz = context.bot_data["tz"]
    handle = f" (@{esc(user.username)})" if user.username else ""
    return (
        f"👤 <b>{esc(user.display_name)}</b>{handle}\n"
        f"Role: {ROLE_LABELS[user.role]}\nStatus: {user.status.value}\n"
        f"Telegram ID: <code>{user.telegram_id}</code>\nRegistered: {esc(fmt_dt(user.created_at, tz))}"
    )


def _groups_text(groups) -> str:
    if not groups:
        return "💬 <b>MG Groups</b>\n\nNo groups authorised yet. A Team Lead can run /creategroup."
    lines = ["💬 <b>MG Groups</b>", ""]
    for g in groups:
        icon = "🟢" if g.status.value == "ACTIVE" else "🚫"
        lines.append(f"{icon} <b>{esc(g.title or 'untitled')}</b> — <code>{g.chat_id}</code> ({g.status.value.lower()})")
    return "\n".join(lines)


@require(Role.SUPER_ADMIN)
async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE, actor: User) -> None:
    with session_scope() as session:
        users = user_service.list_users(session)
        await update.message.reply_text(_users_text(users), reply_markup=users_list_keyboard(users))


@require(Role.SUPER_ADMIN)
async def cmd_groups(update: Update, context: ContextTypes.DEFAULT_TYPE, actor: User) -> None:
    with session_scope() as session:
        groups = group_service.list_groups(session)
        await update.message.reply_text(_groups_text(groups), reply_markup=groups_list_keyboard(groups))


@require(Role.SUPER_ADMIN)
async def cmd_setpassword(update: Update, context: ContextTypes.DEFAULT_TYPE, actor: User) -> None:
    set_prompt(context, "new_password")
    await update.message.reply_text(
        "🔐 Send the <b>new access password</b> (at least 8 characters).\nExisting users keep their access; only new registrations use it.\n/cancel to abort."
    )


async def handle_new_password(update: Update, context: ContextTypes.DEFAULT_TYPE, actor: User) -> None:
    text = (update.message.text or "").strip()
    try:
        await update.message.delete()
    except TelegramError:
        pass
    if actor.role != Role.SUPER_ADMIN:
        clear_prompt(context)
        await context.bot.send_message(actor.telegram_id, "Only the Super Admin can change the password.")
        return
    with session_scope() as session:
        try:
            user_service.set_access_password(session, text)
        except user_service.UserError as exc:
            await context.bot.send_message(actor.telegram_id, f"❌ {esc(str(exc))} Send another password or /cancel.")
            return
    clear_prompt(context)
    await context.bot.send_message(actor.telegram_id, "✅ Access password updated.")
    log.info("Access password changed by %s", actor.telegram_id)


ADD_USER_PROMPT = (
    "➕ <b>Add a user</b>\n\nSend their <b>Telegram ID</b> and <b>name</b>, e.g. <code>123456789 Sarah Lim</code>.\n"
    "They join as a Designer and won't need the access password. Double-check the ID: whoever owns it gets access.\n"
    "/cancel to abort."
)


async def handle_add_user(update: Update, context: ContextTypes.DEFAULT_TYPE, actor: User) -> None:
    if actor.role != Role.SUPER_ADMIN:
        clear_prompt(context)
        await update.message.reply_text("Only the Super Admin can add users.")
        return
    settings = settings_of(context)
    raw_id, _, name = " ".join((update.message.text or "").split()).partition(" ")
    telegram_id = parse_int(raw_id) if raw_id.isascii() else None  # "²".isdigit() is True but int() rejects it
    if telegram_id is None:
        await update.message.reply_text(
            "❌ Start with the Telegram ID (numbers only), then the name, e.g. <code>123456789 Sarah Lim</code>. Try again or /cancel."
        )
        return
    with session_scope() as session:
        try:
            user = user_service.add_user(session, telegram_id, name, settings.super_admin_telegram_id)
        except user_service.UserError as exc:
            await update.message.reply_text(f"❌ {esc(str(exc))} Try again or /cancel.")
            return
        session.commit()
        clear_prompt(context)
        log.info("User %s added by the Super Admin %s", telegram_id, actor.telegram_id)
        # Telegram may refuse a menu for someone who has never opened the bot; /start pushes it again.
        await apply_user_commands(context.bot, user.telegram_id, user.role)
        await update.message.reply_text(
            f"✅ <b>{esc(user.display_name)}</b> added as a Designer.\n"
            "Ask them to open the bot and tap <b>Start</b>. No password needed. "
            "Once they do, the name shown here becomes their Telegram name.\n\n" + _user_card(user, context),
            reply_markup=user_card_keyboard(user, settings.super_admin_telegram_id),
        )


@require(Role.SUPER_ADMIN)
async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, actor: User) -> None:
    # A callback query may be answered exactly once (Telegram rejects a second answerCallbackQuery),
    # and every DB change is committed before any Telegram call.
    query = update.callback_query
    parts = query.data.split(":")
    settings = settings_of(context)
    with session_scope() as session:
        if parts[1] == "users":
            users = user_service.list_users(session)
            await query.answer()
            await safe_edit(update, _users_text(users), users_list_keyboard(users))
            return
        if parts[1] == "add":
            set_prompt(context, "add_user")
            await query.answer()
            await context.bot.send_message(actor.telegram_id, ADD_USER_PROMPT)
            return
        if parts[1] == "groups":
            groups = group_service.list_groups(session)
            await query.answer()
            await safe_edit(update, _groups_text(groups), groups_list_keyboard(groups))
            return
        if parts[1] == "u":
            user_id = parse_int(parts[2] if len(parts) > 2 else None)
            action = parts[3] if len(parts) > 3 else "show"
            role = parse_enum(Role, parts[4] if len(parts) > 4 else None)
            if user_id is None or (action == "role" and role is None):
                await query.answer("Invalid request.", show_alert=True)
                return
            toast = None
            try:
                if action == "role":
                    user = user_service.set_role(session, user_id, role, settings.super_admin_telegram_id)
                    toast = f"Role set to {ROLE_LABELS[user.role]}"
                elif action == "revoke":
                    user = user_service.revoke_user(session, user_id, settings.super_admin_telegram_id)
                    toast = "Access revoked"
                elif action == "restore":
                    user = user_service.restore_user(session, user_id)
                    toast = "Access restored"
                else:
                    user = user_service.get_user(session, user_id)
            except user_service.UserError as exc:
                await query.answer(str(exc), show_alert=True)
                return
            session.commit()
            if user is not None and action in ("role", "restore"):
                # The menu is cached by Telegram per chat, so a role change only reaches the person
                # when it is pushed. Revocation is left alone: a revoked account is refused anyway.
                await apply_user_commands(context.bot, user.telegram_id, user.role)
            await query.answer(toast)
            if user is None:
                await safe_edit(update, "User not found.")
                return
            note = ""
            if action in ("role", "revoke"):
                orphaned = [p.full_name for p in project_service.list_projects(session) if p.lead_id is None and p.status.value not in ("DRAFT", "CANCELLED", "ARCHIVED")]
                if orphaned:
                    note = "\n\n⚠️ <b>Projects without a lead:</b> " + ", ".join(esc(n) for n in orphaned[:10]) + " — set one via /projects → 👑 Project lead."
            await safe_edit(update, _user_card(user, context) + note, user_card_keyboard(user, settings.super_admin_telegram_id))
            return
        if parts[1] == "g":
            chat_id = parse_int(parts[2] if len(parts) > 2 else None)
            action = parts[3] if len(parts) > 3 else ""
            if chat_id is None:
                await query.answer("Invalid request.", show_alert=True)
                return
            group = group_service.get_group(session, chat_id)
            if group is None:
                await query.answer("Group not found", show_alert=True)
                return
            if action == "revoke":
                await query.answer()
                await safe_edit(
                    update,
                    f"Revoke <b>{esc(group.title or chat_id)}</b>?\nThe bot will leave the group and stop posting there.",
                    confirm_revoke_group_keyboard(chat_id),
                )
                return
            if action == "restore":
                group_service.restore_group(session, chat_id)
                session.commit()
                await query.answer("Group restored — re-add the bot if it left")
                groups = group_service.list_groups(session)
                await safe_edit(update, "♻️ Group restored. If the bot left the group, add it again (no token needed).\n\n" + _groups_text(groups), groups_list_keyboard(groups))
                return
            if action == "revoke2":
                group_service.revoke_group(session, chat_id, revoked_by=actor.telegram_id)
                session.commit()
                await query.answer("Group revoked")
                try:
                    await context.bot.leave_chat(chat_id)
                except TelegramError as exc:
                    log.info("leave_chat(%s) failed: %s", chat_id, exc)
                groups = group_service.list_groups(session)
                await safe_edit(update, "🚫 Group revoked.\n\n" + _groups_text(groups), groups_list_keyboard(groups))
                return
            await query.answer()
            return
        await query.answer()
