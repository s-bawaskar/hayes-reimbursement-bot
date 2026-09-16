"""Live discord.py adapter for the tested HAYES message processor."""

from __future__ import annotations

import json
import logging
from decimal import Decimal

import discord
from discord import app_commands
from discord.ext import tasks

from hayes_bot.config import Settings
from hayes_bot.storage import ReceiptStore

from .processor import MessageEvent, MessageProcessor, ProcessOutcome

APPROVE_EMOJI = "\u2705"
REJECT_EMOJI = "\u2757"
REMINDER_INTERVAL_HOURS = 12

logger = logging.getLogger(__name__)


class HayesBot(discord.Client):
    """Discord client that delegates reimbursement behavior to MessageProcessor."""

    def __init__(self, settings: Settings, store: ReceiptStore) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.messages = True
        super().__init__(intents=intents)
        self.settings = settings
        self.store = store
        self.processor = MessageProcessor(store, settings.registered_channel_ids)
        self.command_tree = app_commands.CommandTree(self)
        self.command_tree.on_error = self._on_app_command_error
        self._reconciled = False
        self._register_commands()

    async def setup_hook(self) -> None:
        self._unresolved_reminder.start()

    async def _sync_commands_to_guild(self, guild: discord.abc.Snowflake) -> None:
        self.command_tree.copy_global_to(guild=guild)
        try:
            await self.command_tree.sync(guild=guild)
        except discord.HTTPException:
            logger.exception("Failed to sync commands to guild %s", guild.id)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        logger.info("Joined guild %s (%s); syncing commands", guild.name, guild.id)
        await self._sync_commands_to_guild(guild)

    async def close(self) -> None:
        self._unresolved_reminder.cancel()
        await super().close()

    async def on_ready(self) -> None:
        logger.info("Connected to Discord as %s", self.user)
        if self._reconciled:
            # on_ready can fire again after a gateway reconnect; only reconcile once.
            return
        self._reconciled = True
        for guild in self.guilds:
            await self._sync_commands_to_guild(guild)
        await self._reconcile_registered_channels()

    async def on_error(self, event_method: str, /, *args: object, **kwargs: object) -> None:
        logger.exception("Unhandled error in event handler %s", event_method)

    async def _on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        logger.exception(
            "Slash command %s failed", getattr(interaction.command, "qualified_name", "?"),
            exc_info=error,
        )
        message = "Something went wrong running that command. It has been logged."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            logger.exception("Failed to report slash command error back to the user")

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        outcome = self.processor.process_created_or_edited(
            MessageEvent(
                message_id=str(message.id),
                channel_id=str(message.channel.id),
                author_id=str(message.author.id),
                created_at=message.created_at,
                content=message.content,
            )
        )
        if outcome in (ProcessOutcome.IGNORED_CHANNEL, ProcessOutcome.NOT_A_RECEIPT):
            return
        logger.info(
            "Processed message %s in channel %s: %s",
            message.id, message.channel.id, outcome.value,
        )
        try:
            await self._acknowledge(message, outcome)
        except discord.HTTPException:
            logger.exception(
                "Failed to acknowledge message %s in channel %s",
                message.id, message.channel.id,
            )

    def _review_reason(self, message_id: str) -> str | None:
        receipt = self.store.get_receipt(message_id)
        if receipt is None:
            return None
        calculation = json.loads(receipt["calculation_json"])
        reason = calculation.get("reason")
        return str(reason) if reason else None

    async def _apply_adjustment(
        self, interaction: discord.Interaction, amount: float, reason: str, *, subtract: bool
    ) -> None:
        if not self._is_admin(interaction):
            await interaction.response.send_message(
                "Administrator permission required.", ephemeral=True
            )
            return
        if interaction.channel_id is None:
            await interaction.response.send_message(
                "This command must be used inside a ticket channel.", ephemeral=True
            )
            return
        if amount <= 0:
            await interaction.response.send_message(
                "Amount must be a positive number.", ephemeral=True
            )
            return
        channel_id = str(interaction.channel_id)
        amount_cents = int((Decimal(str(amount)) * 100).to_integral_value())
        if subtract:
            amount_cents = -amount_cents
        try:
            self.store.add_adjustment(
                channel_id, amount_cents, reason, str(interaction.user.id)
            )
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        new_total = self.store.ticket_total_cents(channel_id)
        verb = "Subtracted" if subtract else "Added"
        logger.info(
            "Ticket %s adjusted by %s%.2f (%s) by %s",
            channel_id, "-" if subtract else "+", amount, reason, interaction.user.id,
        )
        await interaction.response.send_message(
            f"{verb} ${amount:.2f} ({reason}). New total: ${new_total / 100:.2f}.",
            ephemeral=True,
        )

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if str(payload.channel_id) not in self.processor.registered_channel_ids:
            return
        channel = await self._resolve_channel(payload.channel_id)
        if channel is None or not hasattr(channel, "fetch_message"):
            return
        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.NotFound:
            return
        except discord.HTTPException:
            logger.exception("Failed to fetch edited message %s", payload.message_id)
            return
        if message.author.bot:
            return
        outcome = self.processor.process_created_or_edited(
            MessageEvent(
                message_id=str(message.id),
                channel_id=str(message.channel.id),
                author_id=str(message.author.id),
                created_at=message.created_at,
                content=message.content,
            )
        )
        logger.info(
            "Processed edited message %s in channel %s: %s",
            message.id, message.channel.id, outcome.value,
        )

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        outcome = self.processor.process_deleted(str(payload.message_id), str(payload.channel_id))
        logger.info(
            "Processed deleted message %s in channel %s: %s",
            payload.message_id, payload.channel_id, outcome.value,
        )

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Use admin reactions as the quick approval/rejection workflow."""
        if payload.user_id == self.user.id:
            return
        if str(payload.channel_id) not in self.processor.registered_channel_ids:
            return
        if payload.member is None or payload.guild_id is None:
            return
        if not self._member_is_admin(payload.member, payload.guild_id):
            return

        emoji = str(payload.emoji)
        message_id = str(payload.message_id)
        try:
            if emoji == APPROVE_EMOJI:
                await self._approve_from_reaction(payload, message_id)
            elif emoji == REJECT_EMOJI:
                await self._reject_from_reaction(payload, message_id)
        except ValueError as error:
            logger.warning("Reaction approval/rejection rejected: %s", error)
            await self._notify_channel(payload.channel_id, str(error))

    async def _approve_from_reaction(
        self, payload: discord.RawReactionActionEvent, message_id: str
    ) -> None:
        amount = self.store.approve_receipt(message_id, str(payload.user_id))
        logger.info(
            "Receipt %s approved by %s for $%.2f", message_id, payload.user_id, amount / 100
        )
        await self._notify_channel(
            payload.channel_id,
            f"Receipt approved by <@{payload.user_id}>: ${amount / 100:.2f} "
            "added to the weekly total.",
        )

    async def _reject_from_reaction(
        self, payload: discord.RawReactionActionEvent, message_id: str
    ) -> None:
        self.store.reject_receipt(
            message_id,
            actor_id=str(payload.user_id),
            reason="Rejected by administrator reaction",
        )
        logger.info("Receipt %s rejected by %s", message_id, payload.user_id)
        await self._notify_channel(
            payload.channel_id,
            f"Receipt rejected by <@{payload.user_id}> and excluded from reimbursement.",
        )

    async def _notify_channel(self, channel_id: int, content: str) -> None:
        """Best-effort channel message; the underlying DB change already succeeded."""
        channel = await self._resolve_channel(channel_id)
        if channel is None or not hasattr(channel, "send"):
            return
        try:
            await channel.send(content)
        except discord.HTTPException:
            logger.exception("Failed to send notification to channel %s", channel_id)

    async def _resolve_channel(self, channel_id: int) -> discord.abc.Messageable | None:
        """Look up a channel, falling back to the API when the gateway cache misses.

        The cache can miss for a channel/thread the bot has real access to -- e.g. an
        archived thread, or a guild whose channels hadn't finished loading yet when
        on_ready fired -- so a cache miss alone must not be treated as "no access".
        """
        channel = self.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await self.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden):
            return None
        except discord.HTTPException:
            logger.exception("Failed to fetch channel %s", channel_id)
            return None

    async def _reconcile_registered_channels(self) -> None:
        logger.info(
            "Starting startup reconciliation for %d channel(s)",
            len(self.processor.registered_channel_ids),
        )
        for channel_id in self.processor.registered_channel_ids:
            channel = await self._resolve_channel(int(channel_id))
            if channel is None or not hasattr(channel, "history"):
                logger.warning("Skipping reconciliation for unavailable channel %s", channel_id)
                continue
            processed = 0
            try:
                async for message in channel.history(limit=self.settings.hayes_reconcile_limit):
                    if message.author.bot:
                        continue
                    self.processor.process_created_or_edited(
                        MessageEvent(
                            message_id=str(message.id),
                            channel_id=str(message.channel.id),
                            author_id=str(message.author.id),
                            created_at=message.created_at,
                            content=message.content,
                        )
                    )
                    processed += 1
            except discord.HTTPException:
                logger.exception("Reconciliation failed for channel %s", channel_id)
                continue
            logger.info("Reconciled %d message(s) in channel %s", processed, channel_id)
        logger.info("Startup reconciliation complete")

    @tasks.loop(hours=REMINDER_INTERVAL_HOURS)
    async def _unresolved_reminder(self) -> None:
        for guild_id in self.store.unresolved_guild_ids():
            guild_settings = self.store.get_guild_settings(guild_id)
            reminder_user_id = guild_settings["reminder_user_id"] if guild_settings else None
            if not reminder_user_id:
                continue
            rows_by_channel: dict[str, list] = {}
            for row in self.store.unresolved_receipts(guild_id):
                rows_by_channel.setdefault(row["channel_id"], []).append(row)
            if not rows_by_channel:
                continue
            logger.info(
                "Sending unresolved-receipt reminders for guild %s, %d channel(s)",
                guild_id, len(rows_by_channel),
            )
            for channel_id, rows in rows_by_channel.items():
                channel = await self._resolve_channel(int(channel_id))
                if channel is None or not hasattr(channel, "send"):
                    continue
                owner = rows[0]["employee_name"] or "This ticket"
                try:
                    await channel.send(
                        f"<@{reminder_user_id}> reminder: {owner} has "
                        f"{len(rows)} unresolved receipt(s) awaiting review."
                    )
                except discord.HTTPException:
                    logger.exception(
                        "Failed to send unresolved reminder to channel %s", channel_id
                    )

    @_unresolved_reminder.before_loop
    async def _before_unresolved_reminder(self) -> None:
        await self.wait_until_ready()

    async def _acknowledge(
        self, message: discord.Message, outcome: ProcessOutcome
    ) -> None:
        if outcome is ProcessOutcome.STORED:
            await message.reply(
                "Receipt recorded and added to the weekly total.", mention_author=False
            )
        elif outcome is ProcessOutcome.INELIGIBLE:
            await message.reply(
                "Receipt stored for audit, but it is ineligible because reimbursement "
                "is not exactly 100%.",
                mention_author=False,
            )
        elif outcome is ProcessOutcome.APPROVAL_REQUIRED:
            await message.add_reaction(APPROVE_EMOJI)
            await message.add_reaction(REJECT_EMOJI)
            await message.reply(
                "Receipt calculated and queued for admin approval. React with ✅ to approve "
                "or ❗ to reject. It is not in the total yet.",
                mention_author=False,
            )
        elif outcome is ProcessOutcome.REVIEW_REQUIRED:
            reason = self._review_reason(str(message.id))
            detail = f" Reason: {reason}" if reason else ""
            await message.reply(
                f"⚠️ **INVALID FORMAT** — this receipt could not be processed "
                f"automatically and has been stored for admin review.{detail}",
                mention_author=False,
            )

    def _register_commands(self) -> None:
        group = app_commands.Group(
            name="reimbursement", description="HAYES reimbursement tools"
        )

        @group.command(
            name="status", description="Show this ticket's reimbursement total so far"
        )
        async def status(interaction: discord.Interaction) -> None:
            if interaction.guild_id is None or not self._guild_configured(interaction.guild_id):
                await interaction.response.send_message(
                    "This server hasn't been set up yet. Ask an admin to run "
                    "`/reimbursement setup` first.",
                    ephemeral=True,
                )
                return
            if interaction.channel_id is None:
                await interaction.response.send_message(
                    "This command must be used inside a ticket channel.", ephemeral=True
                )
                return
            channel_id = str(interaction.channel_id)
            finalization = self.store.get_ticket_finalization(channel_id)
            ticket_status = finalization["status"] if finalization is not None else "OPEN"
            embed = discord.Embed(title="HAYES VIP REIMBURSEMENT", colour=0x2ECC71)
            embed.add_field(
                name="Receipts", value=str(self.store.ticket_receipt_count(channel_id))
            )
            embed.add_field(
                name="Current reimbursement",
                value=f"${self.store.ticket_total_cents(channel_id) / 100:.2f}",
            )
            adjustments_cents = self.store.ticket_adjustments_total_cents(channel_id)
            if adjustments_cents:
                embed.add_field(
                    name="Manual adjustments", value=f"${adjustments_cents / 100:+.2f}"
                )
            embed.add_field(name="Status", value=ticket_status)
            if finalization is not None and finalization["status"] == "FINALIZED":
                embed.add_field(
                    name="Payment", value="Paid" if finalization["paid"] else "Not yet paid"
                )
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @group.command(
            name="add", description="Manually add an amount to this ticket's total"
        )
        @app_commands.describe(
            amount="Dollar amount to add (e.g. 50 or 12.50)",
            reason="Why this adjustment is being made",
        )
        async def add(interaction: discord.Interaction, amount: float, reason: str) -> None:
            await self._apply_adjustment(interaction, amount, reason, subtract=False)

        @group.command(
            name="subtract", description="Manually subtract an amount from this ticket's total"
        )
        @app_commands.describe(
            amount="Dollar amount to subtract (e.g. 50 or 12.50)",
            reason="Why this adjustment is being made",
        )
        async def subtract(interaction: discord.Interaction, amount: float, reason: str) -> None:
            await self._apply_adjustment(interaction, amount, reason, subtract=True)

        @group.command(
            name="unresolved",
            description="List receipts blocking reimbursement finalization",
        )
        async def unresolved(interaction: discord.Interaction) -> None:
            if not self._is_admin(interaction):
                await interaction.response.send_message(
                    "Administrator permission required.", ephemeral=True
                )
                return
            rows = self.store.unresolved_receipts(str(interaction.guild_id))
            if not rows:
                await interaction.response.send_message(
                    "No unresolved receipts found.", ephemeral=True
                )
                return
            lines = ["**Unresolved receipts:**"]
            for row in rows[:20]:
                link = (
                    f"https://discord.com/channels/{interaction.guild_id}/"
                    f"{row['channel_id']}/{row['message_id']}"
                )
                owner = row["employee_name"] or "Unregistered ticket"
                lines.append(
                    f"- [{owner}](<{link}>) | `{row['status']}` | [open receipt](<{link}>)"
                )
            if len(rows) > 20:
                lines.append(f"...and {len(rows) - 20} more.")
            await interaction.response.send_message("\n".join(lines), ephemeral=True)

        @group.command(
            name="reset",
            description="Delete this server's receipt data while preserving ticket registrations",
        )
        @app_commands.describe(confirm="Must be true to permanently delete receipt data")
        async def reset(interaction: discord.Interaction, confirm: bool = False) -> None:
            if not self._is_admin(interaction):
                await interaction.response.send_message(
                    "Administrator permission required.", ephemeral=True
                )
                return
            if not confirm:
                await interaction.response.send_message(
                    "Nothing was deleted. Run `/reimbursement reset confirm:true` to start fresh.",
                    ephemeral=True,
                )
                return
            assert interaction.guild_id is not None
            self.store.reset_receipt_data(str(interaction.guild_id))
            await interaction.response.send_message(
                "This server's receipt data, versions, and audit history were deleted. "
                "Registered tickets were preserved.",
                ephemeral=True,
            )

        @group.command(
            name="setup",
            description="Configure this server's reimbursement admin role (run this first)",
        )
        @app_commands.describe(
            admin_role="Role allowed to manage reimbursements in this server",
            reminder_user="Optional user to ping for unresolved-receipt reminders",
        )
        async def setup(
            interaction: discord.Interaction,
            admin_role: discord.Role,
            reminder_user: discord.User | None = None,
        ) -> None:
            member = interaction.user
            if interaction.guild_id is None or not isinstance(member, discord.Member):
                await interaction.response.send_message(
                    "This command must be used inside a server.", ephemeral=True
                )
                return
            if not (
                member.id == member.guild.owner_id
                or member.guild_permissions.manage_guild
            ):
                await interaction.response.send_message(
                    "You need the 'Manage Server' permission to run this.", ephemeral=True
                )
                return
            self.store.set_guild_settings(
                guild_id=str(interaction.guild_id),
                admin_role_id=str(admin_role.id),
                reminder_user_id=str(reminder_user.id) if reminder_user else None,
                configured_by=str(interaction.user.id),
            )
            reminder_text = (
                f", reminding {reminder_user.mention} of unresolved receipts every "
                f"{REMINDER_INTERVAL_HOURS} hours"
                if reminder_user
                else ""
            )
            await interaction.response.send_message(
                f"Reimbursement admin role set to {admin_role.mention}{reminder_text}.",
                ephemeral=True,
            )

        @group.command(
            name="register",
            description="Register this Ticket King channel for reimbursement tracking",
        )
        @app_commands.describe(
            cid="Employee CID shown on the receipt",
        )
        async def register(interaction: discord.Interaction, cid: str) -> None:
            if not self._is_admin(interaction):
                await interaction.response.send_message(
                    "Administrator permission required.", ephemeral=True
                )
                return
            if interaction.channel_id is None or interaction.guild_id is None:
                await interaction.response.send_message(
                    "This command must be used inside a server ticket channel.",
                    ephemeral=True,
                )
                return
            try:
                channel_name = getattr(interaction.channel, "name", "Unknown employee")
                self.store.register_ticket(
                    channel_id=str(interaction.channel_id),
                    guild_id=str(interaction.guild_id),
                    employee_name=channel_name,
                    cid=cid,
                    registered_by=str(interaction.user.id),
                )
            except ValueError as error:
                await interaction.response.send_message(str(error), ephemeral=True)
                return
            await interaction.response.send_message(
                f"This ticket is now registered as {channel_name} (CID {cid.strip()}).",
                ephemeral=True,
            )

        @group.command(
            name="finalize",
            description="Finalize this ticket whenever it is ready to be paid out",
        )
        @app_commands.describe(
            paid="Has the employee already been paid out in-game?",
            confirm="Must be true to finalize; leave false to preview first",
        )
        async def finalize(
            interaction: discord.Interaction, paid: bool, confirm: bool = False
        ) -> None:
            if not self._is_admin(interaction):
                await interaction.response.send_message(
                    "Administrator permission required.", ephemeral=True
                )
                return
            if interaction.channel_id is None:
                await interaction.response.send_message(
                    "This command must be used inside a ticket channel.", ephemeral=True
                )
                return
            assert interaction.guild_id is not None
            channel_id = str(interaction.channel_id)
            payment_text = "paid" if paid else "not yet paid"
            if not confirm:
                unresolved_count = sum(
                    1
                    for row in self.store.unresolved_receipts(str(interaction.guild_id))
                    if row["channel_id"] == channel_id
                )
                preview = (
                    f"This will finalize the ticket with "
                    f"{self.store.ticket_receipt_count(channel_id)} receipts totaling "
                    f"${self.store.ticket_total_cents(channel_id) / 100:.2f}, and mark it "
                    f"as **{payment_text}**."
                )
                if unresolved_count:
                    preview += (
                        f" It still has {unresolved_count} unresolved receipt(s) that must "
                        "be approved or rejected first."
                    )
                preview += (
                    f"\nRun `/reimbursement finalize paid:{str(paid).lower()} confirm:true` "
                    "to proceed."
                )
                await interaction.response.send_message(preview, ephemeral=True)
                return
            try:
                total_cents = self.store.finalize_ticket(
                    channel_id, str(interaction.user.id), paid=paid
                )
            except ValueError as error:
                await interaction.response.send_message(str(error), ephemeral=True)
                return
            await interaction.response.send_message(
                f"Ticket finalized: ${total_cents / 100:.2f} total, marked as {payment_text}.",
                ephemeral=True,
            )

        @group.command(name="approve", description="Approve a calculated receipt")
        @app_commands.describe(message_id="Discord message ID of the receipt")
        async def approve(interaction: discord.Interaction, message_id: str) -> None:
            if not self._is_admin(interaction):
                await interaction.response.send_message(
                    "Administrator permission required.", ephemeral=True
                )
                return
            try:
                amount = self.store.approve_receipt(message_id, str(interaction.user.id))
            except ValueError as error:
                await interaction.response.send_message(str(error), ephemeral=True)
                return
            await interaction.response.send_message(
                f"Receipt approved: ${amount / 100:.2f} added to the weekly total.",
                ephemeral=True,
            )

        @group.command(name="reject", description="Reject a calculated receipt")
        @app_commands.describe(
            message_id="Discord message ID of the receipt", reason="Reason for rejection"
        )
        async def reject(
            interaction: discord.Interaction, message_id: str, reason: str
        ) -> None:
            if not self._is_admin(interaction):
                await interaction.response.send_message(
                    "Administrator permission required.", ephemeral=True
                )
                return
            try:
                self.store.reject_receipt(message_id, str(interaction.user.id), reason)
            except ValueError as error:
                await interaction.response.send_message(str(error), ephemeral=True)
                return
            await interaction.response.send_message(
                "Receipt rejected and excluded from reimbursement.", ephemeral=True
            )

        self.command_tree.add_command(group)

    def _guild_configured(self, guild_id: int) -> bool:
        return self.store.get_guild_settings(str(guild_id)) is not None

    def _is_admin(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id is None or not isinstance(interaction.user, discord.Member):
            return False
        return self._member_is_admin(interaction.user, interaction.guild_id)

    def _member_is_admin(self, member: discord.Member, guild_id: int) -> bool:
        if member.guild.owner_id == member.id:
            return True
        guild_settings = self.store.get_guild_settings(str(guild_id))
        if guild_settings is None:
            return False
        return any(
            str(role.id) == guild_settings["admin_role_id"] for role in member.roles
        )


def create_bot(settings: Settings) -> HayesBot:
    return HayesBot(settings, ReceiptStore(settings.hayes_database_path))
