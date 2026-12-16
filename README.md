# Care Shop — Telegram shop bot (aiogram 3 + SQLite)

Single file: `bot.py` (+ `Emoji_Premium.json`). Run: `pip install -U -r requirements.txt` then `python bot.py`.
Copy `.env.example` to `.env` (or keep your old `.env`) and set `BOT_TOKEN`, `ADMIN_IDS`.

## Hosting
Deploy this as a long-running worker using the included `Dockerfile` (it starts `python bot.py`). Set `BOT_TOKEN` and `ADMIN_IDS` as environment variables in your hosting provider; keep the real `.env` out of the ZIP and source control. For persistent SQLite data, mount a persistent disk at `/data` and set `DB_PATH=/data/shop.db`. Run only one bot instance because it uses long polling.

## What's new in v5
- **Premium emoji everywhere** — icons come from `Emoji_Premium.json` (hot-reloaded, no restart). Buttons get a real
  icon (`icon_custom_emoji_id`), message text gets `<tg-emoji>`. Admin Panel → `✨ Premium Emoji ON/OFF`.
- **Language** — customers pick Khmer / English (`/language` or the 🌐 menu button; asked on first /start).
- **Support** — `💬 Live Chat` + `Contact Admin` (link to the admin username) + `🏠 Main menu`.
- **Channels** — connect channels for alerts: new orders, deposits (new/approved/rejected), out-of-stock.
- **Payment QR** — shown to customers after they enter a deposit amount.
- **Usernames** — every order alert, deposit and support chat shows the customer's @username + ID + profile link.
- **Admin Panel** — Categories, Orders, Deposits (approve/reject/receipt), Users (find, balance), Broadcast, Stats,
  Settings (QR, Contact admin, Channels, Admins, Texts KM/EN, Default language), Shop open/close, Premium Emoji.

## Premium emoji
`Emoji_Premium.json` = `key -> custom emoji id`. `PE_SLOTS` in `bot.py` says which normal emoji each key replaces
(e.g. `user_games -> 🛒`). A key that is itself an emoji (`"🔒": "123…"`) is used directly.
Admin commands: `/emoji list` (what is wired, unused keys) · `/emoji test` · `/emoji on|off` · `/emoji reload`
· `/emoji 🛒 <id>` · `/emoji clear 🛒|all`. Sending a premium emoji to the bot (while ON) teaches it that icon
(overrides the JSON; `/emoji clear all` removes overrides).
Telegram rule (Bot API 9.4): premium emoji — in text AND on buttons — only show when the **bot owner (the account that
created the bot in @BotFather) has an active Telegram Premium subscription**, or the bot owns a Fragment username.
Otherwise Telegram silently drops them. The bot detects this from Telegram's reply and keeps normal emoji (buttons
never lose their icon); it re-checks every 10 minutes. `/emoji test` tells you the verdict. The Admin Panel shows it too.

## Connect a channel
Add the bot to the channel as admin (Post messages) → Admin Panel → Settings → Channels → Connect → send `@channel`,
its ID, or forward a message from it.

## Notes
- Texts you edit in Settings → Texts have a Khmer and an English version; English customers see the English one
  (or the built-in English default when none is set).
- Errors are logged to the console; customers see a short message and the bot keeps running.

## Orders, username check, alerts (v5.1)
- **Check username (Roblox)** — per product: Admin → Categories → product → `🔎 Check username ON/OFF`. When ON the
  customer enters a Roblox username, the bot looks it up (name, ID, avatar, like the website) and only then lets them pay.
  The username + ID are saved on the order and shown in every alert.
- **Delivery AUTO / MANUAL** — AUTO = instant from stock (as before). MANUAL = no stock needed; the order waits as
  `⏳ pending`, the admin presses `✅ Delivered` (on the alert, or Admin → Orders), the customer is asked to confirm.
- **Confirm received** — after every purchase the customer gets `✅ I received it` and `💬 Chat`. Statuses:
  ⏳ waiting · 📦 delivered · ✅ received · ⚠️ problem (also visible in 🏪 Orders and the admin Orders list).
- **Order chat** — `💬 Chat` opens live chat tied to that order; admins see `Order #id` + @username and can reply
  or start the chat from the order alert. Customers get a `💬 Reply` button on every admin reply.
- **Notifications** — Settings → Notifications: choose, per channel and for admin DMs, which alerts are sent:
  new orders, delivered, received, problem, deposit requests/approved/rejected, out of stock, balance changes,
  new customers, support messages (text). Deposit requests and support chats always reach admins (they have buttons).
- Products that need a username can only be bought in the bot.
- Roblox lookup uses Roblox's public API (needs outbound internet from your server).
