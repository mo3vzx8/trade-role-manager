
import os
import io
import secrets
import sqlite3
import string
import asyncio

import discord
from discord.ext import commands
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GUILD_ID_RAW = os.getenv("GUILD_ID", "").strip()
ROLE_CHANNEL_ID_RAW = os.getenv("ROLE_CHANNEL_ID", "").strip()
FEEDBACK_CHANNEL_ID_RAW = os.getenv("FEEDBACK_CHANNEL_ID", "").strip()
CHAT_CHANNEL_ID_RAW = os.getenv("CHAT_CHANNEL_ID", "").strip()
BUYER_ROLE_NAME = os.getenv("BUYER_ROLE_NAME", "Buyer").strip()
SELLER_ROLE_NAME = os.getenv("SELLER_ROLE_NAME", "Seller").strip()
DATABASE_PATH = os.getenv("DATABASE_PATH", "trade_roles.sqlite3")
SERIAL_PREFIX = os.getenv("SERIAL_PREFIX", "TRD")

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing. Put your bot token in the .env file.")

GUILD_ID = int(GUILD_ID_RAW) if GUILD_ID_RAW else None
ROLE_CHANNEL_ID = int(ROLE_CHANNEL_ID_RAW) if ROLE_CHANNEL_ID_RAW else None
FEEDBACK_CHANNEL_ID = int(FEEDBACK_CHANNEL_ID_RAW) if FEEDBACK_CHANNEL_ID_RAW else None
CHAT_CHANNEL_ID = int(CHAT_CHANNEL_ID_RAW) if CHAT_CHANNEL_ID_RAW else None

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

registration_lock = asyncio.Lock()


# -------------------- Database --------------------

def db_connect():
    parent = os.path.dirname(os.path.abspath(DATABASE_PATH))
    os.makedirs(parent, exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_database():
    with db_connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS member_roles (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                serial TEXT NOT NULL UNIQUE,
                roles TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS recovery_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                serial TEXT NOT NULL,
                recovered_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS vouches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                target_user_id INTEGER NOT NULL,
                voucher_user_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL UNIQUE,
                message_content TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_vouches_target
            ON vouches (guild_id, target_user_id, created_at DESC)
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS filtered_words (
                guild_id INTEGER NOT NULL,
                word TEXT NOT NULL,
                PRIMARY KEY (guild_id, word)
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_filtered_words_guild
            ON filtered_words (guild_id)
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS account_age_alerts (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                account_created_at TEXT NOT NULL,
                alerted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS shop_channels (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                PRIMARY KEY (guild_id, channel_id)
            )
        """)

        columns = {
            row[1]
            for row in db.execute("PRAGMA table_info(member_roles)").fetchall()
        }

        if "role_ids" not in columns:
            db.execute(
                "ALTER TABLE member_roles ADD COLUMN role_ids TEXT NOT NULL DEFAULT ''"
            )

        if "left_at" not in columns:
            db.execute("ALTER TABLE member_roles ADD COLUMN left_at TEXT")

        if "last_seen_at" not in columns:
            db.execute("ALTER TABLE member_roles ADD COLUMN last_seen_at TEXT")


def create_serial():
    alphabet = string.ascii_uppercase + string.digits

    while True:
        part1 = ''.join(secrets.choice(alphabet) for _ in range(4))
        part2 = ''.join(secrets.choice(alphabet) for _ in range(4))
        serial = f"{SERIAL_PREFIX}-{part1}-{part2}"

        with db_connect() as db:
            exists = db.execute(
                "SELECT 1 FROM member_roles WHERE serial = ?",
                (serial,)
            ).fetchone()

        if not exists:
            return serial


def get_member_record(guild_id: int, user_id: int):
    with db_connect() as db:
        return db.execute(
            "SELECT * FROM member_roles WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id)
        ).fetchone()


def get_or_create_member_record(guild_id: int, user_id: int):
    row = get_member_record(guild_id, user_id)

    if row:
        return row["serial"], row["roles"]

    serial = create_serial()

    with db_connect() as db:
        db.execute(
            """
            INSERT OR IGNORE INTO member_roles
            (guild_id, user_id, serial, roles, role_ids)
            VALUES (?, ?, ?, '', '')
            """,
            (guild_id, user_id, serial)
        )

    row = get_member_record(guild_id, user_id)
    return row["serial"], row["roles"]


def save_member_roles(
    guild_id: int,
    user_id: int,
    serial: str,
    roles: list[discord.Role]
):
    role_names = ",".join(sorted({role.name for role in roles}))
    role_ids = ",".join(
        str(role.id) for role in sorted(roles, key=lambda r: r.id)
    )

    with db_connect() as db:
        db.execute(
            """
            UPDATE member_roles
            SET serial = ?, roles = ?, role_ids = ?, left_at = NULL,
                last_seen_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE guild_id = ? AND user_id = ?
            """,
            (serial, role_names, role_ids, guild_id, user_id)
        )


def get_record_by_serial(serial: str):
    with db_connect() as db:
        return db.execute(
            "SELECT * FROM member_roles WHERE serial = ?",
            (serial.strip().upper(),)
        ).fetchone()


def log_recovery(guild_id: int, user_id: int, serial: str):
    with db_connect() as db:
        db.execute(
            """
            INSERT INTO recovery_log (guild_id, user_id, serial)
            VALUES (?, ?, ?)
            """,
            (guild_id, user_id, serial)
        )

        db.execute(
            """
            UPDATE member_roles
            SET left_at = NULL, last_seen_at = CURRENT_TIMESTAMP
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id)
        )


# -------------------- Role helpers --------------------

def find_role(guild: discord.Guild, role_name: str):
    wanted = role_name.casefold()
    return discord.utils.find(
        lambda role: role.name.casefold() == wanted,
        guild.roles
    )


def get_configured_roles(guild: discord.Guild, selected_names: list[str]):
    roles = []

    for role_name in selected_names:
        role = find_role(guild, role_name)

        if role is None:
            raise ValueError(
                f"The role named '{role_name}' was not found. "
                "Check the role name in the .env file."
            )

        if role.is_default() or role.managed:
            raise ValueError(f"The role '{role_name}' cannot be assigned.")

        if guild.me is None or role >= guild.me.top_role:
            raise ValueError(
                f"My bot role must be higher than '{role_name}' "
                "in Server Settings > Roles."
            )

        roles.append(role)

    return roles


async def assign_role_objects(
    member: discord.Member,
    roles: list[discord.Role]
):
    if roles:
        await member.add_roles(
            *roles,
            reason="Trade Role Manager role registration/recovery"
        )


def record_roles_from_database(guild: discord.Guild, record):
    raw_ids = (
        record["role_ids"] or ""
    ).strip() if "role_ids" in record.keys() else ""

    if raw_ids:
        resolved = []

        for value in raw_ids.split(","):
            try:
                role_id = int(value)
            except ValueError:
                continue

            role = guild.get_role(role_id)

            if role is not None:
                resolved.append(role)

        if resolved:
            return resolved

    old_names = [
        name for name in (record["roles"] or "").split(",") if name
    ]

    resolved = []

    for name in old_names:
        role = find_role(guild, name)

        if role is not None:
            resolved.append(role)

    if resolved and "role_ids" in record.keys() and not (
        record["role_ids"] or ""
    ).strip():

        ids_text = ",".join(
            str(role.id) for role in sorted(resolved, key=lambda r: r.id)
        )

        with db_connect() as db:
            db.execute(
                """
                UPDATE member_roles
                SET role_ids = ?, updated_at = CURRENT_TIMESTAMP
                WHERE guild_id = ? AND user_id = ?
                """,
                (ids_text, record["guild_id"], record["user_id"])
            )

    return resolved


# -------------------- Role selection UI --------------------

class RoleSelectionView(discord.ui.View):

    def __init__(self, requester_id: int):
        super().__init__(timeout=180)
        self.requester_id = requester_id
        self.completed = False

    async def interaction_check(
        self,
        interaction: discord.Interaction
    ) -> bool:

        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "This role request belongs to another member.",
                ephemeral=True
            )
            return False

        return True

    async def complete_selection(
        self,
        interaction: discord.Interaction,
        selected_names: list[str]
    ):

        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Use this inside the server.",
                ephemeral=True
            )
            return

        if self.completed:
            await interaction.response.send_message(
                "This request has already been used.",
                ephemeral=True
            )
            return

        member = interaction.user

        async with registration_lock:

            existing = get_member_record(member.guild.id, member.id)

            if existing:
                self.completed = True

                await interaction.response.send_message(
                    "You are already registered!\n"
                    "Use `/myserial` to get your serial privately (DM), "
                    "then `/recover` to restore your roles.\n"
                    "You cannot create a second role registration.",
                    ephemeral=True
                )
                return

            self.completed = True

            try:
                roles = get_configured_roles(
                    member.guild,
                    selected_names
                )

                await assign_role_objects(member, roles)

                serial, _ = get_or_create_member_record(
                    member.guild.id,
                    member.id
                )

                save_member_roles(
                    member.guild.id,
                    member.id,
                    serial,
                    roles
                )

                role_lines = "\n".join(
                    f"• **{role.name}**" for role in roles
                )

                serial_sent = False
                try:
                    await member.send(
                        f"✅ **Role assigned in {member.guild.name}!**\n"
                        f"**Your role(s):**\n{role_lines}\n\n"
                        "**Your serial number:**\n"
                        f"```{serial}```\n"
                        "Keep this serial safe. You may need it to "
                        "recover your role(s) if any issue occurs."
                    )
                    serial_sent = True
                except (discord.Forbidden, discord.HTTPException):
                    pass

                if serial_sent:
                    await interaction.response.send_message(
                        "✅ Your roles have been assigned!\n"
                        "Your serial number was sent to you privately (DM).",
                        ephemeral=True
                    )
                else:
                    await interaction.response.send_message(
                        "✅ Your roles have been assigned!\n"
                        "I couldn't DM you. Open your DMs and use `/myserial` "
                        "to get your serial privately.",
                        ephemeral=True
                    )

                # React to the public role-selection message after success.
                if interaction.message is not None:
                    try:
                        await interaction.message.add_reaction("✅")
                    except (discord.Forbidden, discord.HTTPException):
                        pass

            except discord.Forbidden:
                await interaction.response.send_message(
                    "I couldn't assign the role. Check my "
                    "**Manage Roles** permission and role position.",
                    ephemeral=True
                )

            except ValueError as error:
                await interaction.response.send_message(
                    str(error),
                    ephemeral=True
                )

            except discord.HTTPException:
                await interaction.response.send_message(
                    "Discord couldn't complete the role assignment. "
                    "Please try again later.",
                    ephemeral=True
                )

    @discord.ui.button(
        label="Buyer",
        style=discord.ButtonStyle.primary,
        emoji="🛒"
    )
    async def buyer_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        await self.complete_selection(
            interaction,
            [BUYER_ROLE_NAME]
        )

    @discord.ui.button(
        label="Seller",
        style=discord.ButtonStyle.success,
        emoji="🏷️"
    )
    async def seller_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        await self.complete_selection(
            interaction,
            [SELLER_ROLE_NAME]
        )

    @discord.ui.button(
        label="Both",
        style=discord.ButtonStyle.secondary,
        emoji="🤝"
    )
    async def both_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        await self.complete_selection(
            interaction,
            [BUYER_ROLE_NAME, SELLER_ROLE_NAME]
        )


# -------------------- Vouch backfill --------------------

BACKFILL_BATCH_SIZE = 50

_backfill_running = False


def vouch_target_from_message(message: discord.Message):
    """Return the single vouched member, or None if the message is not a vouch."""
    if message.author.bot or not message.content.strip():
        return None

    unique_targets = {
        member.id: member
        for member in message.mentions
        if isinstance(member, discord.Member)
        and not member.bot
        and member.id != message.author.id
    }

    if len(unique_targets) != 1:
        return None

    return next(iter(unique_targets.values()))


def save_vouch(message: discord.Message, target: discord.Member):
    """Insert the vouch if it is new and return True when a row was added."""
    with db_connect() as db:
        cursor = db.execute(
            """
            INSERT OR IGNORE INTO vouches
            (
                guild_id,
                target_user_id,
                voucher_user_id,
                channel_id,
                message_id,
                message_content,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message.guild.id,
                target.id,
                message.author.id,
                message.channel.id,
                message.id,
                message.content[:4000],
                message.created_at.isoformat(),
                message.created_at.isoformat(),
            ),
        )
        return cursor.rowcount > 0


async def backfill_old_vouches():
    """Scan the full feedback history once and store every historical vouch."""
    global _backfill_running

    if _backfill_running or not FEEDBACK_CHANNEL_ID:
        return

    with db_connect() as db:
        done = db.execute(
            "SELECT 1 FROM vouch_backfill_done WHERE channel_id = ?",
            (FEEDBACK_CHANNEL_ID,),
        ).fetchone()

    if done:
        return

    channel = bot.get_channel(FEEDBACK_CHANNEL_ID)
    if channel is None:
        print("[backfill] Feedback channel not found in cache yet.", flush=True)
        return

    _backfill_running = True
    total_messages = 0
    saved_vouches = 0

    try:
        print(f"[backfill] Scanning feedback channel {channel.id} history...", flush=True)

        async for message in channel.history(
            limit=None,
            oldest_first=True,
        ):
            total_messages += 1

            target = vouch_target_from_message(message)
            if target is None:
                continue

            if save_vouch(message, target):
                saved_vouches += 1

            if total_messages % BACKFILL_BATCH_SIZE == 0:
                print(
                    f"[backfill] Checked {total_messages} message(s), "
                    f"saved {saved_vouches} vouch(es) so far...",
                    flush=True,
                )

        with db_connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO vouch_backfill_done (channel_id) VALUES (?)",
                (FEEDBACK_CHANNEL_ID,),
            )

        print(
            f"[backfill] Done. Checked {total_messages} message(s), "
            f"stored {saved_vouches} historical vouch(es).",
            flush=True,
        )

    except discord.Forbidden:
        print(
            "[backfill] Missing access to the feedback channel history "
            "(need View Channel / Read Message History).",
            flush=True,
        )
    except discord.HTTPException as error:
        print(f"[backfill] Failed: {error}", flush=True)
    finally:
        _backfill_running = False


# -------------------- Bot events --------------------

@bot.event
async def on_ready():
    init_database()
    asyncio.create_task(backfill_old_vouches())

    try:
        if GUILD_ID:
            guild_ref = discord.Object(id=GUILD_ID)

            # Copy globally declared commands into the selected guild first.
            bot.tree.copy_global_to(guild=guild_ref)

            synced = await bot.tree.sync(guild=guild_ref)

            print(
                f"Synced {len(synced)} slash command(s) "
                f"to guild {GUILD_ID}."
            )

            print(
                "Guild commands: "
                + ", ".join(command.name for command in synced)
            )

        else:
            synced = await bot.tree.sync()

            print(
                f"Synced {len(synced)} global slash command(s)."
            )

            print(
                "Global commands: "
                + ", ".join(command.name for command in synced)
            )

    except discord.HTTPException as error:
        print(f"Command sync failed: {error}", flush=True)

    print(f"Logged in as {bot.user} (ID: {bot.user.id})", flush=True)
    print("Trade Role Manager is ready.", flush=True)


@bot.event
async def on_member_remove(member: discord.Member):

    with db_connect() as db:
        db.execute(
            """
            UPDATE member_roles
            SET left_at = CURRENT_TIMESTAMP
            WHERE guild_id = ? AND user_id = ?
            """,
            (member.guild.id, member.id)
        )


@bot.event
async def on_member_join(member: discord.Member):

    # Returning registered members can recover their old roles.
    record = get_member_record(
        member.guild.id,
        member.id
    )

    if record:
        try:
            await member.send(
                f"Welcome back to **{member.guild.name}**!\n"
                "Your previous trade-role registration is saved.\n"
                f"Your serial: `{record['serial']}`\n"
                "Use `/recover` in the server with this serial "
                "to restore your role(s)."
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

    # Warn about accounts younger than 30 days, once per member/server.
    account_age = discord.utils.utcnow() - member.created_at

    if account_age.days < 30:

        with db_connect() as db:
            already_alerted = db.execute(
                """
                SELECT 1 FROM account_age_alerts
                WHERE guild_id = ? AND user_id = ?
                """,
                (member.guild.id, member.id)
            ).fetchone()

            if not already_alerted:

                db.execute(
                    """
                    INSERT OR IGNORE INTO account_age_alerts
                    (guild_id, user_id, account_created_at)
                    VALUES (?, ?, ?)
                    """,
                    (
                        member.guild.id,
                        member.id,
                        member.created_at.isoformat()
                    )
                )

                age_days = max(0, account_age.days)

                embed = discord.Embed(
                    title="⚠️ NEW ACCOUNT ALERT",
                    description=(
                        f"{member.mention}\n\n"
                        "**Attention everyone!**\n"
                        "Please be careful when dealing with this member. "
                        "This account is newly created and is less than "
                        "30 days old.\n\n"
                        f"**Account Age:** {age_days} day(s)\n\n"
                        "**تنبيه يا شباب!**\n"
                        "خلي بالكم عند التعامل مع العضو ده، حسابه جديد "
                        "ولسه مكملش 30 يوم.\n\n"
                        "*This is an automated age warning, not an "
                        "accusation of suspicious activity.*"
                    ),
                    color=discord.Color.orange()
                )

                embed.set_footer(
                    text="Trade Manager • Account age notice"
                )

                for channel_id in (
                    FEEDBACK_CHANNEL_ID,
                    CHAT_CHANNEL_ID
                ):

                    if not channel_id:
                        continue

                    channel = member.guild.get_channel(channel_id)

                    if channel is None:
                        continue

                    try:
                        await channel.send(
                            content=member.mention,
                            embed=embed,
                            allowed_mentions=discord.AllowedMentions(
                                users=True
                            )
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        pass


# -------------------- Filter system --------------------

def is_filtered(guild_id: int, content: str):
    words = content.casefold().split()
    with db_connect() as db:
        rows = db.execute(
            "SELECT word FROM filtered_words WHERE guild_id = ?",
            (guild_id,),
        ).fetchall()
        forbidden = {row["word"].casefold() for row in rows}

    return any(word in forbidden for word in words)


@bot.tree.command(
    name="filter",
    description="Manage filtered words that cause messages to be deleted."
)
@app_commands.describe(
    action="add, remove, or list",
    word="Word(s) to filter - space separated for multiple words"
)
@app_commands.choices(action=[
    app_commands.Choice(name="Add", value="add"),
    app_commands.Choice(name="Remove", value="remove"),
    app_commands.Choice(name="List", value="list"),
])
@app_commands.checks.has_permissions(manage_messages=True)
async def filter_cmd(
    interaction: discord.Interaction,
    action: str,
    word: str = None,
):
    words = [w.casefold() for w in word.split()] if word else []
    if interaction.guild is None:
        await interaction.response.send_message("Use in server.", ephemeral=True)
        return

    guild_id = interaction.guild.id

    if action == "list":
        with db_connect() as db:
            rows = db.execute(
                "SELECT word FROM filtered_words WHERE guild_id = ?",
                (guild_id,),
            ).fetchall()

        all_words = [row["word"] for row in rows]
        await interaction.response.send_message(
            f"Filtered words: {', '.join(all_words) if all_words else 'None'}",
            ephemeral=True
        )

    elif action in ["add", "remove"] and word:
        with db_connect() as db:
            if action == "add":
                db.executemany(
                    "INSERT OR IGNORE INTO filtered_words (guild_id, word) VALUES (?, ?)",
                    [(guild_id, w) for w in words],
                )
            else:
                db.executemany(
                    "DELETE FROM filtered_words WHERE guild_id = ? AND word = ?",
                    [(guild_id, w) for w in words],
                )
        verb = "Added" if action == "add" else "Removed"
        await interaction.response.send_message(
            f"{verb}: {', '.join(words)}", ephemeral=True
        )
    else:
        await interaction.response.send_message("Invalid usage.", ephemeral=True)


# -------------------- Shop system --------------------

def shop_kind_for_channel(guild_id: int, channel_id: int):
    with db_connect() as db:
        row = db.execute(
            "SELECT kind FROM shop_channels WHERE guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        ).fetchone()
    return row["kind"] if row else None


def save_shop_channel(guild_id: int, channel_id: int, kind: str):
    with db_connect() as db:
        db.execute(
            """
            INSERT INTO shop_channels (guild_id, channel_id, kind)
            VALUES (?, ?, ?)
            ON CONFLICT (guild_id, channel_id) DO UPDATE SET kind = excluded.kind
            """,
            (guild_id, channel_id, kind),
        )


@bot.tree.command(
    name="buy",
    description="Add a channel as a Buy Shop channel."
)
@app_commands.describe(channel="The channel to mark as Buy Shop")
@app_commands.checks.has_permissions(manage_channels=True)
async def buy_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if interaction.guild is None:
        await interaction.response.send_message("Use in server.", ephemeral=True)
        return
    save_shop_channel(interaction.guild.id, channel.id, "buy")
    await interaction.response.send_message(
        f"{channel.mention} is now a **Buy Shop** channel.",
        ephemeral=True,
    )


@bot.tree.command(
    name="sell",
    description="Add a channel as a Sell Shop channel."
)
@app_commands.describe(channel="The channel to mark as Sell Shop")
@app_commands.checks.has_permissions(manage_channels=True)
async def sell_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if interaction.guild is None:
        await interaction.response.send_message("Use in server.", ephemeral=True)
        return
    save_shop_channel(interaction.guild.id, channel.id, "sell")
    await interaction.response.send_message(
        f"{channel.mention} is now a **Sell Shop** channel.",
        ephemeral=True,
    )


def build_shop_embed(message: discord.Message, kind: str):
    content = message.content.strip()

    if kind == "buy":
        title = "Buying Request"
        role_label = "Buyer"
        color = discord.Color.green()
        footer = "Buy Shop • Trade Manager"
    else:
        title = "For Sale"
        role_label = "Seller"
        color = discord.Color.gold()
        footer = "Sell Shop • Trade Manager"

    if content:
        description = f"# {content[:1000]}"
    else:
        description = None

    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=message.created_at,
    )

    embed.set_author(
        name=message.author.display_name,
        icon_url=message.author.display_avatar.url,
    )

    embed.add_field(
        name=role_label,
        value=message.author.mention,
        inline=False,
    )

    for attachment in message.attachments:
        if attachment.content_type and attachment.content_type.startswith("image/"):
            embed.set_image(url=attachment.url)
            break

    embed.set_footer(text=footer)
    return embed


async def handle_shop_message(message: discord.Message, kind: str):
    files = []
    image_count = 0
    for attachment in message.attachments:
        if attachment.content_type and attachment.content_type.startswith("image/"):
            image_count += 1
            if image_count == 1:
                continue
        try:
            data = await attachment.read()
        except discord.HTTPException:
            continue
        files.append(discord.File(io.BytesIO(data), filename=attachment.filename))

    embed = build_shop_embed(message, kind)

    try:
        await message.channel.send(embed=embed, files=files)
    except (discord.Forbidden, discord.HTTPException):
        return

    try:
        await message.delete()
    except (discord.Forbidden, discord.HTTPException):
        pass


# -------------------- Vouches system --------------------


@bot.event
async def on_message(message: discord.Message):

    if message.author.bot or message.guild is None:
        return

    # Check for filtered words.
    if is_filtered(message.guild.id, message.content):
        try:
            await message.delete()
            return
        except (discord.Forbidden, discord.HTTPException):
            pass

    # Shop channels: convert the message to a nice embed.
    shop_kind = shop_kind_for_channel(message.guild.id, message.channel.id)
    if shop_kind:
        await handle_shop_message(message, shop_kind)
        return

    # Role registration trigger.
    if not ROLE_CHANNEL_ID or message.channel.id == ROLE_CHANNEL_ID:

        trigger = message.content.strip().casefold()

        if trigger in {"role", "رول"}:

            record = get_member_record(
                message.guild.id,
                message.author.id
            )

            if record:

                await message.channel.send(
                    f"{message.author.mention} **You are already registered!**\n"
                    "Use `/myserial` to get your serial privately (DM), "
                    "then `/recover` to restore your role(s).\n"
                    "A new role registration is not allowed.",
                    allowed_mentions=discord.AllowedMentions(users=True)
                )

            else:

                view = RoleSelectionView(
                    requester_id=message.author.id
                )

                await message.channel.send(
                    f"{message.author.mention} **Which role do you need?**",
                    view=view,
                    allowed_mentions=discord.AllowedMentions(users=True)
                )

    # A feedback message mentioning exactly one other human becomes a vouch.
    if (
        FEEDBACK_CHANNEL_ID
        and message.channel.id == FEEDBACK_CHANNEL_ID
    ):

        target = vouch_target_from_message(message)

        if target is not None:
            save_vouch(message, target)

            # React to feedback once it qualifies as a saved vouch.
            try:
                await message.add_reaction("✅")
            except (discord.Forbidden, discord.HTTPException):
                pass

    await bot.process_commands(message)


@bot.event
async def on_message_edit(
    before: discord.Message,
    after: discord.Message
):

    if after.guild is None or after.author.bot:
        return

    with db_connect() as db:

        existing = db.execute(
            "SELECT id FROM vouches WHERE message_id = ?",
            (after.id,)
        ).fetchone()

        if (
            FEEDBACK_CHANNEL_ID
            and after.channel.id == FEEDBACK_CHANNEL_ID
        ):

            mentioned_members = [
                member
                for member in after.mentions
                if not member.bot and member.id != after.author.id
            ]

            unique_targets = {
                member.id: member
                for member in mentioned_members
            }

            if len(unique_targets) == 1 and after.content.strip():

                target = next(iter(unique_targets.values()))

                if existing:

                    db.execute(
                        """
                        UPDATE vouches
                        SET target_user_id = ?,
                            message_content = ?,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE message_id = ?
                        """,
                        (
                            target.id,
                            after.content[:4000],
                            after.id
                        )
                    )

                else:

                    db.execute(
                        """
                        INSERT OR IGNORE INTO vouches
                        (
                            guild_id,
                            target_user_id,
                            voucher_user_id,
                            channel_id,
                            message_id,
                            message_content
                        )
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            after.guild.id,
                            target.id,
                            after.author.id,
                            after.channel.id,
                            after.id,
                            after.content[:4000]
                        )
                    )

                try:
                    await after.add_reaction("✅")
                except (discord.Forbidden, discord.HTTPException):
                    pass

            elif existing:

                db.execute(
                    "DELETE FROM vouches WHERE message_id = ?",
                    (after.id,)
                )

        elif existing:

            db.execute(
                "DELETE FROM vouches WHERE message_id = ?",
                (after.id,)
            )


@bot.event
async def on_message_delete(message: discord.Message):

    with db_connect() as db:
        db.execute(
            "DELETE FROM vouches WHERE message_id = ?",
            (message.id,)
        )


# -------------------- Vouches command --------------------

@bot.tree.command(
    name="vouches",
    description="View the feedback and vouches received by a member."
)
@app_commands.describe(
    member="The member whose vouches you want to view"
)
async def vouches(
    interaction: discord.Interaction,
    member: discord.Member
):

    if interaction.guild is None:
        await interaction.response.send_message(
            "Use this command inside the server.",
            ephemeral=True
        )
        return

    with db_connect() as db:

        rows = db.execute(
            """
            SELECT
                voucher_user_id,
                message_content,
                created_at,
                message_id,
                channel_id
            FROM vouches
            WHERE guild_id = ? AND target_user_id = ?
            ORDER BY created_at DESC
            LIMIT 10
            """,
            (interaction.guild.id, member.id)
        ).fetchall()

        total = db.execute(
            """
            SELECT COUNT(*)
            FROM vouches
            WHERE guild_id = ? AND target_user_id = ?
            """,
            (interaction.guild.id, member.id)
        ).fetchone()[0]

        unique_vouchers = db.execute(
            """
            SELECT COUNT(DISTINCT voucher_user_id)
            FROM vouches
            WHERE guild_id = ? AND target_user_id = ?
            """,
            (interaction.guild.id, member.id)
        ).fetchone()[0]

    embed = discord.Embed(
        title=f"⭐ Vouches for {member.display_name}",
        description=(
            f"**Total vouches:** {total}\n"
            f"**Unique vouchers:** {unique_vouchers}\n\n"
            "These are member-submitted feedback messages, "
            "not a guarantee of a safe transaction."
        ),
        color=discord.Color.gold()
    )

    if not rows:

        embed.add_field(
            name="No vouches yet",
            value="This member has no saved feedback.",
            inline=False
        )

    else:

        for row in rows:

            voucher = interaction.guild.get_member(
                row["voucher_user_id"]
            )

            voucher_name = (
                voucher.display_name
                if voucher
                else f"User {row['voucher_user_id']}"
            )

            content = row["message_content"]

            if len(content) > 900:
                content = content[:897] + "..."

            link = (
                f"https://discord.com/channels/"
                f"{interaction.guild.id}/"
                f"{row['channel_id']}/"
                f"{row['message_id']}"
            )

            value = (
                f"{content}\n\n"
                f"— **{discord.utils.escape_markdown(voucher_name)}** "
                f"· [Original feedback]({link})"
            )

            embed.add_field(
                name="Vouch",
                value=value[:1024],
                inline=False
            )

    embed.set_footer(
        text="Showing up to 10 most recent vouches"
    )

    await interaction.response.send_message(
        embed=embed,
        ephemeral=True
    )


@bot.tree.command(
    name="clear",
    description="Delete a number of recent messages in this channel."
)
@app_commands.describe(
    amount="Number of messages to delete (1-500)"
)
@app_commands.checks.has_permissions(manage_messages=True)
async def clear_cmd(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 500]
):
    if interaction.guild is None or not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("Use in a text channel.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    try:
        deleted = await interaction.channel.purge(limit=amount)
        deleted_count = len(deleted)
    except (discord.Forbidden, discord.HTTPException):
        await interaction.followup.send(
            "I don't have permission to delete messages here.",
            ephemeral=True
        )
        return

    await interaction.followup.send(
        f"Deleted {deleted_count} message(s).",
        ephemeral=True
    )


# -------------------- Recovery commands --------------------

@bot.tree.command(
    name="recover",
    description="Recover your saved roles using your original serial number."
)
@app_commands.describe(
    serial="Your original serial number, for example TRD-AB12-CD34"
)
async def recover(
    interaction: discord.Interaction,
    serial: str
):

    if (
        interaction.guild is None
        or not isinstance(interaction.user, discord.Member)
    ):

        await interaction.response.send_message(
            "This command can only be used inside the server.",
            ephemeral=True
        )
        return

    record = get_record_by_serial(serial)

    if record is None:
        await interaction.response.send_message(
            "That serial number was not found. Check it and try again.",
            ephemeral=True
        )
        return

    if record["guild_id"] != interaction.guild.id:
        await interaction.response.send_message(
            "This serial number belongs to a different server.",
            ephemeral=True
        )
        return

    if record["user_id"] != interaction.user.id:
        await interaction.response.send_message(
            "This serial number is not linked to your Discord account. "
            "Only its original owner can recover these roles.",
            ephemeral=True
        )
        return

    roles = record_roles_from_database(
        interaction.guild,
        record
    )

    if not roles:
        await interaction.response.send_message(
            "The saved role IDs could not be found in this server. "
            "Please contact an administrator.",
            ephemeral=True
        )
        return

    try:

        for role in roles:

            if role.is_default() or role.managed:
                raise ValueError(
                    f"The saved role '{role.name}' cannot be assigned."
                )

            if (
                interaction.guild.me is None
                or role >= interaction.guild.me.top_role
            ):
                raise ValueError(
                    f"Move the bot's highest role above '{role.name}' "
                    "and try again."
                )

        await assign_role_objects(
            interaction.user,
            roles
        )

        log_recovery(
            interaction.guild.id,
            interaction.user.id,
            record["serial"]
        )

        await interaction.response.send_message(
            "✅ **Your saved roles have been restored!**\n"
            + "\n".join(
                f"• **{role.name}**"
                for role in roles
            ),
            ephemeral=True
        )

    except discord.Forbidden:

        await interaction.response.send_message(
            "I couldn't restore the roles. Check my "
            "**Manage Roles** permission and role position.",
            ephemeral=True
        )

    except ValueError as error:

        await interaction.response.send_message(
            str(error),
            ephemeral=True
        )

    except discord.HTTPException:

        await interaction.response.send_message(
            "Discord couldn't restore the roles. Please try again later.",
            ephemeral=True
        )


@bot.tree.command(
    name="myserial",
    description="Show your saved role recovery serial."
)
async def myserial(interaction: discord.Interaction):

    if interaction.guild is None:
        await interaction.response.send_message(
            "Use this command inside the server.",
            ephemeral=True
        )
        return

    record = get_member_record(
        interaction.guild.id,
        interaction.user.id
    )

    if not record:
        await interaction.response.send_message(
            "You don't have a saved serial yet. "
            "Type `role` or `رول` in the role channel first.",
            ephemeral=True
        )
        return

    saved_roles = record_roles_from_database(
        interaction.guild,
        record
    )

    role_text = (
        ", ".join(role.name for role in saved_roles)
        if saved_roles
        else (record["roles"] or "No roles saved")
    )

    try:
        await interaction.user.send(
            f"**Your serial in {interaction.guild.name}:** "
            f"`{record['serial']}`\n"
            f"**Saved roles:** {role_text}\n"
            "Keep your serial private."
        )
        await interaction.response.send_message(
            "✅ Your serial was sent to your DMs.",
            ephemeral=True
        )
    except (discord.Forbidden, discord.HTTPException):
        await interaction.response.send_message(
            "I couldn't DM you. Open your server DMs from this bot "
            "and try again.",
            ephemeral=True
        )


# -------------------- Start bot --------------------

bot.run(TOKEN)
