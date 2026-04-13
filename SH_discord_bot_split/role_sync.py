from __future__ import annotations

import asyncio
import logging
from typing import Optional

import discord
from discord import app_commands

from app import client, tree
from config import (
    PRIVATE_GUILD_ID,
    PRIVATE_ROLE_SH_ID,
    PUBLIC_GUILD_ID,
    PUBLIC_ROLE_FUN_SH_ID,
    PUBLIC_ROLE_SH_ID,
    SYNC_INTERVAL_MINUTES,
)

log = logging.getLogger("role_sync")

_ready_once = False
_public_guild: Optional[discord.Guild] = None
_private_guild: Optional[discord.Guild] = None
_public_role_sh: Optional[discord.Role] = None
_public_role_fun: Optional[discord.Role] = None
_private_role_sh: Optional[discord.Role] = None
_user_locks: dict[int, asyncio.Lock] = {}
_reconcile_task: Optional[asyncio.Task] = None


def _lock_for(user_id: int) -> asyncio.Lock:
    lock = _user_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_locks[user_id] = lock
    return lock


async def resolve_objects() -> None:
    global _public_guild, _private_guild, _public_role_sh, _public_role_fun, _private_role_sh

    _public_guild = client.get_guild(PUBLIC_GUILD_ID)
    _private_guild = client.get_guild(PRIVATE_GUILD_ID)

    if not _public_guild:
        raise RuntimeError(f"Bot is not in PUBLIC guild {PUBLIC_GUILD_ID}")
    if not _private_guild:
        raise RuntimeError(f"Bot is not in PRIVATE guild {PRIVATE_GUILD_ID}")

    _public_role_sh = _public_guild.get_role(PUBLIC_ROLE_SH_ID)
    _public_role_fun = _public_guild.get_role(PUBLIC_ROLE_FUN_SH_ID)
    _private_role_sh = _private_guild.get_role(PRIVATE_ROLE_SH_ID)

    if not _public_role_sh:
        raise RuntimeError(f"PUBLIC_ROLE_SH_ID not found: {PUBLIC_ROLE_SH_ID}")
    if not _public_role_fun:
        raise RuntimeError(f"PUBLIC_ROLE_FUN_SH_ID not found: {PUBLIC_ROLE_FUN_SH_ID}")
    if not _private_role_sh:
        raise RuntimeError(f"PRIVATE_ROLE_SH_ID not found: {PRIVATE_ROLE_SH_ID}")


async def chunk_members_once() -> None:
    assert _public_guild and _private_guild
    try:
        await _public_guild.chunk(cache=True)
    except Exception:
        log.exception("Failed to chunk public guild members (continuing).")
    try:
        await _private_guild.chunk(cache=True)
    except Exception:
        log.exception("Failed to chunk private guild members (continuing).")


async def private_has_sh(user_id: int) -> bool:
    assert _private_guild and _private_role_sh
    member = _private_guild.get_member(user_id)
    if member is None:
        try:
            member = await _private_guild.fetch_member(user_id)
        except discord.NotFound:
            return False
        except discord.Forbidden:
            log.warning("No permission to fetch_member in private guild.")
            return False
        except discord.HTTPException:
            log.exception("HTTP error while fetch_member(private).")
            return False
    return any(r.id == _private_role_sh.id for r in member.roles)


async def get_public_member(user_id: int) -> Optional[discord.Member]:
    assert _public_guild
    member = _public_guild.get_member(user_id)
    if member is None:
        try:
            member = await _public_guild.fetch_member(user_id)
        except discord.NotFound:
            return None
        except discord.Forbidden:
            log.warning("No permission to fetch_member in public guild.")
            return None
        except discord.HTTPException:
            log.exception("HTTP error while fetch_member(public).")
            return None
    return member



async def apply_public_roles(member: discord.Member, want_sh: bool, reason: str) -> bool:
    assert _public_role_sh and _public_role_fun
    has_sh = any(r.id == _public_role_sh.id for r in member.roles)
    has_fun = any(r.id == _public_role_fun.id for r in member.roles)

    # В паблике всегда должна оставаться только ОДНА из двух ролей.
    # want_sh=True  -> оставить только NULL, удалить FUN NULL.
    # want_sh=False -> оставить только FUN NULL, удалить NULL.
    to_add: list[discord.Role] = []
    to_remove: list[discord.Role] = []

    if want_sh:
        if has_fun:
            to_remove.append(_public_role_fun)
        if not has_sh:
            to_add.append(_public_role_sh)
    else:
        if has_sh:
            to_remove.append(_public_role_sh)
        if not has_fun:
            to_add.append(_public_role_fun)

    if not to_add and not to_remove:
        return False

    try:
        if to_remove:
            await member.remove_roles(*to_remove, reason=reason)
        if to_add:
            await member.add_roles(*to_add, reason=reason)
        log.info(
            "RoleSync applied for %s (%s): want_NULL=%s add=%s remove=%s",
            member,
            member.id,
            want_sh,
            [r.id for r in to_add],
            [r.id for r in to_remove],
        )
        return True
    except discord.Forbidden:
        log.error("Forbidden while editing roles for %s (%s). Check role hierarchy.", member, member.id)
        return False
    except discord.HTTPException:
        log.exception("HTTP error while editing roles for %s (%s).", member, member.id)
        return False


async def sync_user(user_id: int, *, force_private_absent: bool = False, source: str = "") -> bool:
    if not _public_guild:
        await resolve_objects()
    async with _lock_for(user_id):
        want_sh = False if force_private_absent else await private_has_sh(user_id)
        pub_member = await get_public_member(user_id)
        if pub_member is None:
            return False
        reason = f"RoleSync ({source}): private NULL={'YES' if want_sh else 'NO'}"
        return await apply_public_roles(pub_member, want_sh, reason=reason)



async def reconcile_once(*, source: str) -> int:
    if not _public_guild:
        await resolve_objects()
    assert _public_guild

    # Проверяем весь паблик, чтобы исправлять и такие случаи:
    # - у человека сразу NULL и FUN NULL
    # - у человека нет ни одной роли, но по приватке одну нужно поставить
    # - у человека устаревшая роль после выхода из приватки
    candidates = [m for m in _public_guild.members if not m.bot]
    changed = 0
    for member in candidates:
        try:
            did = await sync_user(member.id, source=f"reconcile:{source}")
            if did:
                changed += 1
        except Exception:
            log.exception("Unexpected error while reconciling user %s", member.id)
    log.info("Reconcile(%s): checked=%d changed=%d", source, len(candidates), changed)
    return changed


async def _reconcile_loop_runner() -> None:
    await client.wait_until_ready()
    while not client.is_closed():
        try:
            await reconcile_once(source="periodic")
        except Exception:
            log.exception("Periodic reconcile failed")
        await asyncio.sleep(max(1, SYNC_INTERVAL_MINUTES) * 60)


async def startup() -> None:
    global _ready_once, _reconcile_task
    if _ready_once:
        return
    _ready_once = True
    await resolve_objects()
    await chunk_members_once()
    if _reconcile_task is None or _reconcile_task.done():
        _reconcile_task = asyncio.create_task(_reconcile_loop_runner())
    asyncio.create_task(reconcile_once(source="startup"))
    log.info("RoleSync ready. Public=%s Private=%s", _public_guild, _private_guild)


async def handle_private_member_update(before: discord.Member, after: discord.Member) -> None:
    if after.guild.id != PRIVATE_GUILD_ID:
        return
    before_has = any(r.id == PRIVATE_ROLE_SH_ID for r in before.roles)
    after_has = any(r.id == PRIVATE_ROLE_SH_ID for r in after.roles)
    if before_has != after_has:
        await sync_user(after.id, source="private_role_update")


async def handle_private_member_remove(member: discord.Member) -> None:
    if member.guild.id != PRIVATE_GUILD_ID:
        return
    await sync_user(member.id, force_private_absent=True, source="private_member_remove")


async def handle_private_member_ban(guild: discord.Guild, user: discord.User) -> None:
    if guild.id != PRIVATE_GUILD_ID:
        return
    await sync_user(user.id, force_private_absent=True, source="private_member_ban")


@app_commands.command(name="sync", description="Синхронизировать роли пользователя в паблике по роли NULL в приватке")
@app_commands.describe(user="Кого синхронизировать")
async def sync_cmd(interaction: discord.Interaction, user: discord.User) -> None:
    if not interaction.user.guild_permissions.manage_roles:
        await interaction.response.send_message("Нет прав (нужно Manage Roles).", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    changed = await sync_user(user.id, source=f"manual_by:{interaction.user.id}")
    await interaction.followup.send(
        f"Готово. Пользователь: {user.mention}. Изменения: {'ДА' if changed else 'НЕТ' }.",
        ephemeral=True,
    )


@app_commands.command(name="syncall", description="Сверить всех кандидатов (у кого NULL/FUN NULL в паблике)")
async def syncall_cmd(interaction: discord.Interaction) -> None:
    if not interaction.user.guild_permissions.manage_roles:
        await interaction.response.send_message("Нет прав (нужно Manage Roles).", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    changed = await reconcile_once(source=f"manual_all_by:{interaction.user.id}")
    await interaction.followup.send(f"Сверка выполнена. Изменения: {changed}.", ephemeral=True)


tree.add_command(sync_cmd)
tree.add_command(syncall_cmd)
