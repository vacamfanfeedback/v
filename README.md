# VEXA

## Before first start
Discord Developer Portal -> your app -> Bot -> turn on **Message Content Intent** (needed for `!panel`) -> Save.
The bot must be in your VEXA server (invite link: https://discord.gg/yeAzNrVr5j).

## Start it
1. Put your bot token in a file called `.env`:  `DISCORD_TOKEN=your-token`
2. `pip install -r requirements.txt`
3. `python bot.py`

First start uploads the animated emojis in the `emojis` folder to your bot by itself (about a minute). Nothing else to do.
Invite the bot with the `bot` and `applications.commands` scopes.

## Access (who can use VEXA)
Only people who are **in the VEXA server and approved by the owner** can use `/setup` and `/bill`. The owner always can.
1. In your server, type `!panel`. The bot posts a **Request access** panel (and deletes your message).
2. Someone taps **Request access**. The owner gets a DM with their profile: account age, when they joined,
   profile picture, and a risk level (LOW / MEDIUM / HIGH, flagged "FRESH ACCOUNT" if under a week old), plus **Accept / Decline**.
3. They get a DM with the answer. A declined person can ask again after 24 hours.
4. Leaving the server cuts access immediately. `!revoke @user` removes someone (use the member's ID if they left).
The owner needs DMs open from server members so the bot can message them. People paying an invoice don't need access, only people who bill.

## Use it
- `/setup` — two steps: pick how you get paid, connect your email.
  - Email needs an **app password** (not your normal one). Gmail: myaccount.google.com/apppasswords
- `/bill 12` — posts the card. Done.

When the payer sends the exact amount, the card flips to **Paid** by itself.
No email connected? Press **Mark paid** on the card.

## Emojis
All 41 are animated GIFs: `vx_*.gif` in `emojis/` (also in `vexa_emojis.zip`). The bot uploads them by itself on first start.
To add by hand instead: Developer Portal -> your app -> Emojis -> upload them all (names come from the filenames).
To swap one later: delete it in the portal, replace the GIF, restart.
These are bot emojis: only the bot can use them (you won't see them in the emoji picker), and the bot needs no Nitro.
Everyone who sees a card sees them animate. Using them yourself, as server emojis, would need Nitro for animated ones.

## Good to know
- Every person who uses `/setup` has their own payment methods and email. Cards pay out to whoever ran `/bill`.
- To limit who can use the commands: Server Settings → Integrations → your bot.
- Keep `secret.key` with `vexa.db`. It unlocks the saved app passwords.
