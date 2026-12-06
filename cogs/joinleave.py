import logging
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from discord.ext import commands
from discord.ext.commands import CooldownMapping

from modules.discord_search import fetch_author_stats
from modules.dtypes import GuildId, InviterId, RoleId, UserId
from modules.result import Err, Ok
from modules.security_utils import check_verified_role_manageable
from modules.utils import format_ordinal

if TYPE_CHECKING:
    from modules.BotCore import BotCore
    from modules.ConfigDB import ConfigDB
    from modules.InvitesDB import InvitesDB

log = logging.getLogger(__name__)

# A mass prune fires one leave event per kicked member. The message search behind
# each stats lookup is far slower than the events arrive, so shed the burst instead
# of queueing hundreds of searches; normal departures are unaffected.
_LEAVE_STATS_COOLDOWN: CooldownMapping[discord.Member] = CooldownMapping.from_cooldown(3, 10.0, lambda m: m.guild.id)


class JoinLeaveLogCog(commands.Cog):
    """A cog for logging member join and leave events to a specified channel."""

    def __init__(self, bot: BotCore, config_db: ConfigDB, invites_db: InvitesDB) -> None:
        self.bot = bot
        self.config_db = config_db
        self.invites_db = invites_db

    async def _log_event(
        self,
        member: discord.Member,
        title: str,
        color: discord.Colour,
        description_parts: list[str],
    ) -> None:
        config = await self.config_db.get_guild_config(GuildId(member.guild.id))
        log_channel_id = config.join_leave_log_channel_id

        if not log_channel_id:
            log.warning("Log channel not available, cannot send join/leave log.")
            return

        embed = discord.Embed(
            color=color,
            timestamp=discord.utils.utcnow(),
            description="\n".join(description_parts),
        )

        # Use member's display name and avatar for the author field
        embed.set_author(
            name=f"{member.name} ({member.display_name})",
            icon_url=member.display_avatar,
        )
        embed.set_thumbnail(url=member.display_avatar)
        embed.title = title

        log_channel = self.bot.get_channel(log_channel_id)
        if not isinstance(log_channel, discord.TextChannel):
            log.warning(
                "Configured join/leave log channel %d not found or is not a text channel for guild %d.",
                log_channel_id,
                member.guild.id,
            )
            return

        try:
            # Defensively disable all pings. Only display mentions.
            await log_channel.send(embed=embed)
        except discord.Forbidden:
            log.warning("Permission denied sending join/leave log in guild %s", member.guild.id)
            self.bot.dispatch(
                "security_alert",
                guild_id=member.guild.id,
                risk_level="HIGH",
                details=(
                    f"**Join/Leave Log Permission Error**\n"
                    f"I cannot send messages to the configured **Join/Leave Log** channel ({log_channel.mention}).\n"
                    "Please check that I have `Send Messages` and `Embed Links` permissions."
                ),
                warning_type="join_leave_log_permission",
            )
        except discord.HTTPException:
            log.exception("Failed to send message to join/leave log channel")

    async def _autovalidate_member(
        self,
        verified_role_id: RoleId,
        member: discord.Member,
        invite: discord.Invite | None = None,
    ) -> discord.Role | None:
        """Automatically assign verified role id if user looks safe.

        Logic:
        1. BOTS and accounts newer than 7 days are never auto-verified.
        2. If invite info is available, reject if the INVITER is a bot.
        3. If member has strong 'user_indicators' (nitro, avatar, etc) and old account, verify them.
           (This works even if the invite is None/Deleted).
        """
        verified_role: discord.Role | None = None

        if not verified_role_id:
            return verified_role

        # Explicitly exclude bots from verification
        if member.bot:
            return None

        # Accounts newer than 7 days are never auto-verified
        if (discord.utils.utcnow() - member.created_at).days < 7:
            return None

        # 2. User Account Indicators
        # Log properties that indicate a real, established user account
        user_indicators: list[str] = []
        if member.accent_colour:
            user_indicators.append(f"accent_colour={member.accent_colour}")
        if member.display_banner:
            user_indicators.append("has_display_banner=True")
        if member.avatar_decoration:
            user_indicators.append("has_avatar_decoration=True")
        if member.guild_avatar:
            user_indicators.append("has_guild_avatar=True")
        if member.premium_since:
            user_indicators.append(f"boosting_since={member.premium_since}")

        # PublicUserFlags
        def valid_flag(flag: str) -> bool:
            return flag != "spammer" and not flag.startswith("hypesquad_")

        public_flags = [flag_name for flag_name, has_flag in member.public_flags if has_flag and valid_flag(flag_name)]
        if public_flags:
            user_indicators.append(f"public_flags={','.join(public_flags)}")

        # MemberFlags
        if member.flags.completed_onboarding:
            user_indicators.append("completed_onboarding=True")
        if member.flags.bypasses_verification:
            user_indicators.append("bypasses_verification=True")

        log.info(
            "Member join: %s (%d). Indicators: %s",
            str(member),
            member.id,
            "; ".join(user_indicators) if user_indicators else "None",
        )

        # 1. Invite Security Checks
        if invite and invite.inviter and not invite.inviter.bot and invite.uses < 5 and invite.created_at:
            age = discord.utils.utcnow() - invite.created_at
            if age.days < 3:
                user_indicators.append("safe_invite=True")

        if user_indicators:
            role = member.guild.get_role(verified_role_id)
            if role:
                result = check_verified_role_manageable(member.guild, role)
                if not result.ok:
                    is_hierarchy = result.source == "hierarchy"
                    self.bot.dispatch(
                        "security_alert",
                        guild_id=member.guild.id,
                        risk_level="HIGH",
                        details=(
                            f"**{'Auto-Verification Failed' if is_hierarchy else 'Auto-Verification Blocked'}**\n"
                            f"**{'Failed' if is_hierarchy else 'Blocked'}** auto-verification for {member.mention}. "
                            + (
                                f"I cannot assign the `verified_role_id` ({role.mention}): {result.reason}"
                                if is_hierarchy
                                else (
                                    f"The configured `verified_role_id` ({role.mention})"
                                    f" has disallowed permissions: {result.reason}"
                                )
                            )
                        ),
                        warning_type="role_hierarchy" if is_hierarchy else "dangerous_role_assignment",
                    )
                else:
                    # All checks passed, assign the role
                    await member.add_roles(role, reason="Auto-verified on join")
                    verified_role = role  # Save for logging

        return verified_role

    async def _handle_join_logging(
        self,
        member: discord.Member,
        inviter_id: InviterId,
        verified_role: discord.Role | None,
    ) -> None:
        config = await self.config_db.get_guild_config(GuildId(member.guild.id))
        if not config.join_leave_log_channel_id:
            return

        # Determine Title and Color
        if member.flags.did_rejoin:
            title = "Member Rejoined"
            color = discord.Colour.blue()
        else:
            title = "Member Joined"
            color = discord.Colour.green()

        if member.bot:
            title += " [BOT]"

        # Build Description
        # Only filter by completed_onboarding if any members have completed it
        any_completed = any(m.flags.completed_onboarding for m in member.guild.members if not m.bot)
        member_count = sum(
            1
            for m in member.guild.members
            if not m.bot and len(m.roles) > 1 and (not any_completed or m.flags.completed_onboarding)
        )

        description = [
            f"{member.mention} was the {format_ordinal(member_count)} member to join.",
            f"Account created: {discord.utils.format_dt(member.created_at, 'F')} \
({discord.utils.format_dt(member.created_at, 'R')})",
        ]

        if inviter_id:
            description.append(f"**Invited by:** <@{inviter_id}>")

        if verified_role:
            description.append(f"**Auto-verified with:** {verified_role.mention}")

        await self._log_event(member, title, color, description)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Handle logging when a new member joins or rejoins the server.

        Bots are logged immediately.
        Humans are logged via `on_invite_recorded` to ensure invite tracking is complete.
        """
        # Bots do not get auto-verified by this system, but we log them immediately.
        if member.bot:
            await self._handle_join_logging(member, inviter_id=None, verified_role=None)
        elif "megaseller" in member.name or "megalinks" in member.name:
            await member.ban(reason="Spam account.")

    @commands.Cog.listener()
    async def on_invite_recorded(
        self,
        member: discord.Member,
        inviter_id: InviterId,
        invite_code: str | None,
    ) -> None:
        """Handle logging and verification for human members after invite processing is complete."""
        # Refresh member from cache to ensure roles are up-to-date
        member = member.guild.get_member(member.id) or member

        config = await self.config_db.get_guild_config(GuildId(member.guild.id))

        # Attempt to find the specific invite object to perform security checks
        invite: discord.Invite | None = None
        if not member.bot and invite_code:
            try:
                # Iterate active invites to find the object (for age/metadata checks)
                for inv in await member.guild.invites():
                    if inv.code == invite_code:
                        invite = inv
                        break
            except Exception:
                log.exception("Failed to resolve invite object for verification checks")

        # Perform deferred verification for humans
        verified_role: discord.Role | None = None
        if config.verified_role_id:
            # Check if role is already there
            role = member.guild.get_role(config.verified_role_id)
            if role and role in member.roles:
                verified_role = role
            # If not, try to autovalidate
            elif not member.bot:
                verified_role = await self._autovalidate_member(config.verified_role_id, member, invite)

        await self._handle_join_logging(member, inviter_id, verified_role)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Handle logging when a member leaves the server."""
        config = await self.config_db.get_guild_config(GuildId(member.guild.id))
        if not config.join_leave_log_channel_id:
            return  # This guild hasn't configured this feature, so we do nothing.

        title = "Member Left"
        color = discord.Colour.orange()

        if member.bot:
            title += " [BOT]"

        # Format the roles the member had
        roles = [r.mention for r in member.roles if r.id != member.guild.default_role.id]
        roles_str = " ".join(roles) if roles else "None"

        # Prepare description lines
        description = [f"{member.mention} has left the server."]
        if member.joined_at:
            description.append(
                f"**Joined:** {discord.utils.format_dt(member.joined_at, 'F')} \
({discord.utils.format_dt(member.joined_at, 'R')})",
            )

        description.append(f"**Roles:** {roles_str}")

        if not member.bot:
            try:
                inviter_id = await self.invites_db.get_inviter_by_invitee(
                    UserId(member.id),
                    GuildId(member.guild.id),
                )
                if inviter_id:
                    description.append(f"**Invited by:** <@{inviter_id}>")
            except Exception:
                log.exception("Failed to get inviter from DB for leave log")

            if _LEAVE_STATS_COOLDOWN.update_rate_limit(member) is None:
                stats = await fetch_author_stats(self.bot.http, GuildId(member.guild.id), UserId(member.id))
                match stats:
                    case Ok((count, ts)):
                        last = f" - last seen {discord.utils.format_dt(datetime.fromisoformat(ts), 'R')}" if ts else ""
                        description.append(f"**Messages:** {count:,}{last}")
                    case Err(e):
                        log.warning("Failed to fetch author stats for leave log: %s", e)

        await self._log_event(member, title, color, description)


async def setup(bot: BotCore) -> None:
    """Add the cog to the bot."""
    await bot.add_cog(JoinLeaveLogCog(bot=bot, config_db=bot.config_db, invites_db=bot.invites_db))
