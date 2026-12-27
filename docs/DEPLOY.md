# Deploying for 24/7 at minimum cost

Order matters: start the slow steps (domain warmup, Meta verification) first.

## 1. Sending domain and inboxes (day 0)

1. Buy a separate domain for outreach (never your main domain).
2. Add it to Google Workspace and create 2 mailboxes on it.
3. DNS: SPF (`v=spf1 include:_spf.google.com ~all`), DKIM (from the Workspace admin console), DMARC (`v=DMARC1; p=none; rua=mailto:you@your-main-domain`).
4. Turn on 2-step verification for each mailbox and create an **app password**. Put them in `.env` as `MAILBOXES=addr:app-password,addr2:app-password2`.
5. Warm up: use the inboxes normally for two weeks, and set `WARMUP_START_DATE` to the day real sends begin. The app then ramps from 5 to 25 sends per inbox per day.

## 2. Telegram bot (5 minutes)

1. Message `@BotFather`, run `/newbot`, copy the token into `TELEGRAM_BOT_TOKEN` in `.env`.
2. On your PC, run `python scripts/telegram_setup.py`, open the link it prints and press Start. It fills in `TELEGRAM_CHAT_ID` and sends a test message.
3. Restart the app. On a server, copy both `TELEGRAM_` lines into its `.env`.

## 3. AI keys

Gemini: create a key at https://aistudio.google.com/apikey in a project without billing and set `GEMINI_API_KEY`. This covers finding, scoring and drafting.

Claude (needed once emails go out, for replies):

Create a key in the Claude Console and set `ANTHROPIC_API_KEY`. Set a monthly spend limit there as a safety net.

## 4. Free server: Oracle Cloud Always Free

1. Create an Oracle Cloud account (a card is needed for verification; Always Free resources are not charged).
2. Create a VM: shape `VM.Standard.A1.Flex` (Ampere ARM), 1-2 OCPU, 6-12 GB RAM, Ubuntu 24.04. If your region has no capacity, try again later or another availability domain.
3. SSH in and install Docker:

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && newgrp docker
```

4. Get the code and config onto the server:

```bash
git clone <your repo url> ai-outreach && cd ai-outreach
cp .env.example .env && chmod 600 .env && nano .env
cp facts.example.yaml facts.yaml && nano facts.yaml
mkdir -p data && sudo chown 10001 data   # the app runs as user 10001, not root
docker compose up -d --build
docker compose logs -f app
```

`restart: unless-stopped` brings the app back after crashes and reboots. No ports need opening: the app listens on 127.0.0.1 only.

Fallback if Oracle is unavailable: any small VPS (Hetzner CX22 or similar) with the same steps.

## 5. Public HTTPS for WhatsApp (free Cloudflare Tunnel)

Only needed for WhatsApp. Email and Telegram work without it.

1. Add any domain you own to Cloudflare (the sending domain works).
2. Cloudflare dashboard -> Zero Trust -> Networks -> Tunnels -> Create tunnel -> copy the token.
3. Add a public hostname, e.g. `hooks.your-domain.com` -> `http://app:8000`.
4. Put `TUNNEL_TOKEN=...` in `.env` and run `docker compose --profile tunnel up -d`.

## 6. WhatsApp Cloud API (Meta, direct)

1. Create a Meta Business account and a WhatsApp app in Meta for Developers; use a new SIM, not your personal number. Business verification can take days.
2. Copy the phone number id, a permanent system-user access token and the app secret into `WA_PHONE_NUMBER_ID`, `WA_ACCESS_TOKEN`, `WA_APP_SECRET`. Pick any `WA_VERIFY_TOKEN`.
3. Webhook URL: `https://hooks.your-domain.com/webhooks/whatsapp`, verify token = `WA_VERIFY_TOKEN`, subscribe to `messages`.
4. Set `WA_DISPLAY_NUMBER` (country code + number, no `+`). Every email then carries a wa.me link with the lead's reference code, which is how a WhatsApp chat is matched to its lead.

## 7. Monitoring (free)

- UptimeRobot: add an HTTP monitor on `https://hooks.your-domain.com/health` every 5 minutes, alerting to your email or Telegram.
- Failed jobs message you on Telegram (at most once an hour per job).
- The 21:00 digest shows leads, sends, replies, bounces, handoffs and AI spend.

## 8. Go-live checklist

- [ ] `facts.yaml` has only true claims; `never_say` reviewed
- [ ] `pytest -q` passes
- [ ] Test email to your own address looks right (footer, opt-out line, wa.me link)
- [ ] Telegram buttons work on a test draft
- [ ] `APPROVAL_MODE_DEFAULT=manual` for the first two weeks
- [ ] Bounce rate watched in the digest; `/pause` if anything looks wrong
- [ ] DPDP Act checked for storing personal data

## Dashboard

Set `ADMIN_TOKEN` in `.env` (`openssl rand -hex 32` makes a good one). The app only listens on the server itself, so open an SSH tunnel from your PC and keep it running:

```bash
ssh -L 8000:127.0.0.1:8000 ubuntu@<server-ip>
```

Then open http://127.0.0.1:8000. If you set up the Cloudflare Tunnel for WhatsApp, the dashboard is also at `https://hooks.your-domain.com`, protected by this password, so keep it long and private. Ten wrong passwords block an address for 15 minutes. For a second lock, add a Cloudflare Access policy (free) that allows only your email on that hostname, with a bypass for `/webhooks/whatsapp`.

## Admin API

With `ADMIN_TOKEN` set:

```bash
curl -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8000/admin/status
curl -X POST -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8000/admin/run/discovery
```

Jobs: `discovery`, `pipeline`, `cold_sends`, `inbox`, `replies`, `telegram`, `evening`, `backup`.
