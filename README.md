# Trade Role Manager (Python)

## 1) Requirements
- Python 3.10 or newer
- A Discord bot application
- `discord.py` 2.x

## 2) Install
Open CMD in this folder and run:

```bat
py -m pip install -r requirements.txt
```

Copy `.env.example` to `.env`, then fill in:
- `DISCORD_TOKEN`
- `GUILD_ID`
- `ROLE_CHANNEL_ID`

Do not share your bot token with anyone.

## 3) Discord Developer Portal
In your bot application:
1. Open **Bot**.
2. Enable **Server Members Intent**.
3. Enable **Message Content Intent**.
4. Invite the bot with the `bot` and `applications.commands` scopes.
5. Give it **Manage Roles**, **View Channels**, **Send Messages**, and **Embed Links** permissions.

## 4) Role order
In Server Settings > Roles, move the bot's role ABOVE both `Buyer` and `Seller`.
The bot cannot assign roles that are above its highest role.

## 5) Run
```bat
py main.py
```

In the configured `#role` channel, a member types exactly:
- `role`
- `رول`

The bot posts a role-selection prompt. The member who triggered it can click Buyer, Seller, or Both. The successful assignment and serial are shown privately to that member.

## 6) Recovery
The member can use:
- `/myserial` to view their saved serial.
- `/recover serial:TRD-XXXX-XXXX` to restore their saved roles.

The serial is bound to the original Discord user ID. It is not a password and cannot be used by another account to claim the roles.

## Important Discord limitation
Discord does not allow a bot to send an ephemeral interaction response as a direct reply to an ordinary message. Therefore, the initial prompt appears in the channel, while the selection result and serial are private (ephemeral).

## Notes
- SQLite database file is created automatically as `trade_roles.sqlite3`.
- Back up this file regularly.
- If the bot token was ever posted publicly, reset it in the Developer Portal immediately.


## V3: Vouches and new-account alerts

Add these values to your existing `.env`:
- `FEEDBACK_CHANNEL_ID`: ID of the `#feedback` channel.
- `CHAT_CHANNEL_ID`: ID of the `#chat` channel.

The bot automatically saves a vouch when a message in the configured feedback channel mentions exactly one other non-bot member. It stores the author, target, message, channel, and message ID. Editing a feedback message updates/removes its vouch; deleting the original message removes its vouch.

Use `/vouches member:@Member` to view up to 10 most recent vouches, with a total count and unique voucher count. The command response is private to the person who invoked it.

When a member joins with a Discord account younger than 30 days, the bot sends a bilingual warning in both configured channels. It alerts only once per member per server, including if they leave and rejoin. The notice is an age-only caution, not a scam accusation.

The original SQLite file is preserved. New tables are added automatically; do not delete or replace `trade_roles.sqlite3`.
