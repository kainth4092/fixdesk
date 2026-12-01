# Support Desk Communication Channels Setup Guide (`CHANNELS_SETUP.md`)

This guide walks step-by-step through connecting **Telegram (Long Polling)** — our primary live channel — as well as optional **Email (IMAP/SMTP)**, **Slack (Socket Mode)**, and **Microsoft Teams** to the Fixdesk Support Desk.

> [!IMPORTANT]
> **Security Rule**: Every secret/token goes **only** in your `.env` file (ignored by `.gitignore`). Never commit `.env` or paste tokens into docs or source files.
> **Allowlist Rule**: External channels fail closed — only messages from allowlisted Telegram users/chats, email senders, or Slack channels listed in `.env` are accepted. Everything else is ignored and logged.
> **No Open Ports Required**: Telegram uses outbound HTTPS long polling (`getUpdates`), Slack uses Socket Mode, and Email uses outbound IMAP polling — zero public webhook ports need to be exposed on your laptop or EC2 firewall.

---

## 1. Telegram Bot (Long Polling — Recommended Primary Channel)

Telegram bots take under 2 minutes to set up and work immediately from your phone with zero extra server ports.

### Step 1: Create a Bot with `@BotFather` *(Telegram menu labels may change across app updates)*
1. Open Telegram (mobile or Desktop) and search for **`@BotFather`** (verified with a blue checkmark).
2. Tap **Start** (or send `/start`), then send:
   ```text
   /newbot
   ```
3. Follow the two prompts:
   - **Bot display name**: e.g., `Fixdesk Support Bot`
   - **Bot username** *(must end with `bot`)*: e.g., `fixdesk_ops_support_bot`
4. `@BotFather` replies with your **HTTP API Token** (looks like `123456789:AAH_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`). Keep this strictly secret — it is your `TELEGRAM_BOT_TOKEN`.
5. *(Optional for group chats)* If adding the bot to an engineering group chat, send `/setprivacy` to `@BotFather` -> pick your bot -> choose **Disable** so it can read messages without requiring `@bot` prefix, then invite the bot to your group.

### Step 2: Find Your Telegram User ID & Chat ID
1. Open your newly created bot in Telegram (`t.me/<your_bot_username>`) and tap **Start** (or send `hello`).
2. To get your numeric **User ID**, message **`@userinfobot`** or **`@RawDataBot`** on Telegram (or after adding `TELEGRAM_BOT_TOKEN` to `.env`, open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` once in your browser after sending `hello` and read `"from": {"id": 123456789}` and `"chat": {"id": ...}`).
   *(Be sure to remove `@RawDataBot` from any group chat afterward.)*
3. For a private 1-on-1 DM with the bot, your **`chat.id`** equals your numeric User ID. For a group/supergroup chat, the **`chat.id`** is negative (e.g., `-1001234567890`).

### Step 3: Add to `.env`
```ini
TELEGRAM_BOT_TOKEN=123456789:AAH_your_bot_token_here
TELEGRAM_ALLOWED_USERS=123456789,@your_username
TELEGRAM_ALLOWED_CHATS=
TELEGRAM_POLL_TIMEOUT=20
```
- If you only set `TELEGRAM_ALLOWED_USERS`, only allowlisted users can interact (even inside DMs).
- If you also set `TELEGRAM_ALLOWED_CHATS`, messages must come from BOTH an allowlisted user (if set) AND an allowlisted chat.
- Leave both empty -> fail-closed (all external Telegram messages rejected).

---

## 2. Email (IMAP Polling + SMTP Reply)

The Email worker checks an inbox/folder every **30 seconds** for `UNSEEN` messages and replies on the same email thread via SMTP.

### Step 1: Enable IMAP in Gmail *(menu names may change across updates)*
1. Open Gmail in a desktop browser -> Click the **Gear icon (Settings)** -> **See all settings**.
2. Open the **Forwarding and POP/IMAP** tab.
3. Under **IMAP access**, select **Enable IMAP** -> click **Save Changes**. *(Note: Gmail has been phasing out the manual toggle on some accounts where IMAP is always enabled by default — if the toggle isn't visible, IMAP is already active.)*

### Step 2: Create a Dedicated Gmail Label/Folder *(Recommended)*
1. In Gmail left sidebar, scroll down and click **`+` Create new label** -> name it e.g. `Support`.
2. *(Optional)* Create a Gmail filter (`Filter messages like these`) to apply the `Support` label automatically to incoming support emails and skip Inbox if desired, OR leave `IMAP_FOLDER=INBOX`.

### Step 3: Generate a Gmail App Password
*(Regular Google account passwords are rejected by IMAP/SMTP.)*
1. Ensure **2-Step Verification** is enabled on your Google Account ([myaccount.google.com/security](https://myaccount.google.com/security)).
2. Visit **Google Account -> Security -> 2-Step Verification -> App passwords** (or search `"App passwords"` in the Google Account search bar, as Google occasionally moves this link).
3. Enter app name `Fixdesk` -> click **Create**.
4. Copy the 16-character app password (spaces optional).

### Step 4: Add to `.env`
```ini
IMAP_HOST=imap.gmail.com
IMAP_USER=your.support@gmail.com
IMAP_APP_PASSWORD=abcd_efgh_ijkl_mnop
IMAP_FOLDER=INBOX
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
EMAIL_ALLOWED_SENDERS=manager@company.com,your.personal@gmail.com
```
*(You can also allow an entire company domain using `@company.com`.)*

---

## 3. Slack App (Socket Mode — No Public URL Needed)

Slack **Socket Mode** opens an outbound WebSocket connection (`xapp-...`) to Slack, so no public webhook URL is required.

### Step 1: Create App & Enable Socket Mode
*(Slack dashboard section names may vary slightly over time.)*
1. Go to [api.slack.com/apps](https://api.slack.com/apps) -> **Create New App** -> **From scratch**.
2. Name it `Fixdesk Support`, pick your workspace, and click **Create App**.
3. In left sidebar -> **Socket Mode** -> toggle **Enable Socket Mode** ON.
4. Prompted to create an App-Level Token: name it `socket-token`, add scope **`connections:write`**, click **Generate**, and copy the **`xapp-...`** token (`SLACK_APP_TOKEN`).

### Step 2: Add Bot Token Scopes
1. Left sidebar -> **OAuth & Permissions** -> scroll to **Scopes -> Bot Token Scopes**.
2. Add these scopes:
   - `app_mentions:read` (for `@bot` mentions in channels)
   - `channels:history` (read messages in public channels)
   - `groups:history` (read messages in private channels)
   - `im:history` (read direct messages to the bot)
   - `chat:write` (send status & resolution replies in thread)
   - `users:read` (display sender names cleanly)

### Step 3: Subscribe to Events
1. Left sidebar -> **Event Subscriptions** -> toggle **Enable Events** ON.
2. Expand **Subscribe to bot events** -> **Add Bot User Event**:
   - `app_mention`
   - `message.channels`
   - `message.groups`
   - `message.im`
3. Click **Save Changes**.

### Step 4: Install App & Invite Bot
1. Left sidebar -> **Install App** -> **Install to Workspace** -> **Allow**.
2. Copy the **Bot User OAuth Token** starting with **`xoxb-...`** (`SLACK_BOT_TOKEN`).
3. In Slack, open your target channel (e.g. `#support-desk`) and send:
   ```text
   /invite @Fixdesk Support
   ```
4. Right-click the channel name -> **View channel details** -> scroll to the bottom to copy the **Channel ID** (looks like `C0123456789`).
   *(To also allow Direct Messages to the bot, include `dm` or your Slack user ID `U01234567` in `SLACK_ALLOWED_CHANNELS`.)*

### Step 5: Add to `.env`
```ini
SLACK_BOT_TOKEN=xoxb-your-bot-token
SLACK_APP_TOKEN=xapp-your-app-token
SLACK_ALLOWED_CHANNELS=C0123456789,dm
```

---

## 4. Microsoft Teams (Admin Setup Only)

Microsoft Teams is provided as a stub and does **not** run automatically in local mode because Microsoft Bot Framework requires an Azure Bot registration and a public HTTPS endpoint:
1. A Microsoft 365 / Entra ID Tenant Administrator must open Azure Portal -> **Azure Bot** -> create a Multi-Tenant or Single-Tenant Bot resource.
2. Provide your public HTTPS webhook URL (`https://<your-domain>/support/messages/teams`) as the Messaging Endpoint.
3. Grant Teams channel permissions, generate an App ID & Client Secret, and add the app package inside **Teams Admin Center -> Manage apps** (menu paths vary slightly across Azure Portal updates).
See [TEAMS_SETUP.md](docs/TEAMS_SETUP.md) for full enterprise details.

---

## 5. Starting & Checking Channels

- **Automatic with Backend**: Running `uvicorn backend.main:app --host 0.0.0.0 --port 8000` (or `make start-backend`) automatically starts every configured channel worker and skips unconfigured ones with an info log line.
- **Standalone Worker Process**: You can also run workers separately via:
  ```bash
  make channels
  ```
- **Live Status & Toggles**: Open **Support** in the web UI ([http://localhost:3000](http://localhost:3000)) to see each channel's live status (`Connected`, `Not configured`, `Paused`, or `Error`), last received message timestamp, and On/Off switches.
