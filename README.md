# AI client outreach

Finds freelance leads, emails them, chats with anyone who replies, and hands the lead to you on Telegram once they are warm. Built for the lowest running cost: one Python process, SQLite, free lead sources, Gemini's free tier for bulk work and Claude Haiku 5.5 for replies.

## What it does

1. **Finds leads** every morning from OpenStreetMap (free, legal) and Google results through Serper (2,500 free queries).
2. **Enriches** each lead: reads its website and takes a public business email from the site (Hunter only as a fallback).
3. **Scores** fit 0 to 100 with Gemini and keeps leads at 60 or more.
4. **Drafts** one personal first email plus two follow-ups. While approval mode is `manual`, every draft comes to Telegram first.
5. **Sends** from your own Google Workspace inboxes on a slow ramp (5 a day per inbox, +2 a day, up to 25), weekdays 10:00 to 18:00 IST. Follow-ups go out on day 3 and day 7 in the same thread.
6. **Reads replies** over IMAP every 3 minutes and **WhatsApp** messages through the Meta webhook.
7. **Decides** what to do with each reply in one policy gate (`app/policy.py`): stop for good, hand off to you, wait, draft for approval, or send.
8. **Alerts you** on Telegram (and email) when interest reaches 50, the lead asks about price, a call or whether it is a bot, or the AI has sent 4 replies.

## Monthly cost

| Item | Cost |
| --- | --- |
| Server | Rs 0 on Oracle Cloud Always Free (or about Rs 450-650 on Hetzner) |
| Sending domain | about Rs 85 |
| 2 Google Workspace inboxes | about Rs 390 |
| Gemini free tier (searches, scoring, first emails) | Rs 0, with a daily limit |
| Claude Haiku 5.5 (replies only) | under Rs 100 for ~50 conversations |
| Serper, OpenStreetMap, Telegram, Cloudflare Tunnel, WhatsApp service replies | Rs 0 |
| **Total** | **about Rs 600-750** |

Rough estimates; re-check prices before paying. `/status` in Telegram shows the real AI spend from the `llm_calls` table.

## Quick start (local)

```bash
python -m venv .venv
.venv/Scripts/activate            # Windows; on Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env              # fill in GEMINI_API_KEY, SERPER_API_KEY, ADMIN_TOKEN; the rest later
cp facts.example.yaml facts.yaml  # your services, portfolio and rules
pytest -q
uvicorn app.main:app --port 8000 --workers 1
```

Run **one** process only: the scheduler lives inside it.

## Which AI does what

`BULK_PROVIDER` (searches, scoring, first emails) is `gemini` and `CHAT_PROVIDER` (replies to people) is `claude`. Set either to the other name to change it.

Google may use free tier content to improve its products and reviewers may read it, so replies stay on Claude, and email addresses and phone numbers are removed from anything sent to Gemini. Names in website text can still get through. Create the Gemini key in a project without billing, or calls are charged. When the free limit is reached, leads wait and work continues on a later run.

Without a Claude key, anyone who replies is handed straight to you.

## Dashboard

Set `ADMIN_TOKEN` in `.env` to a long random value, start the app and open http://127.0.0.1:8000. The password is that value. The Dashboard page shows people reached, emails, replies and hot leads, a performance chart, how well the leads fit, the path from found to client, what each AI job is doing, the best leads, what needs you, and cost. Businesses (pick one to see its contact details, score and why), Messages, Credits and cost, and System have their own pages. The moon button switches between day and night. It updates every few seconds and is read-only. Set `OWNER_NAME` to show your name.

To look at it without any keys, with made-up data that costs nothing and sends nothing:

```bash
python scripts/demo.py            # http://127.0.0.1:8010, password: demo
```

Costs come from logged tokens and searches multiplied by the prices in `.env`, so update the prices when you change models. Server, domain and inbox rent are not included.

## Running 24/7

See [docs/DEPLOY.md](docs/DEPLOY.md): Oracle Always Free VM, Docker Compose with `restart: unless-stopped`, Cloudflare Tunnel for the WhatsApp webhook, UptimeRobot for health checks.

## Schedule

| When (IST) | Job |
| --- | --- |
| 07:00 daily | Discovery |
| Every 30 min | Enrich, score, draft |
| Every 10 min | Cold sends (window and daily cap apply) |
| Every 3 min | Read inboxes: replies, bounces, unsubscribes |
| Every 1 min | Send approved replies, retry failed AI calls |
| Every 5 s | Telegram buttons and commands |
| 21:00 daily | No-response sweep, bounce guard, digest |
| 03:00 daily | SQLite backup, 7 kept |

## Telegram

Setup: put the token from `@BotFather` in `.env`, then run `python scripts/telegram_setup.py`.

Buttons on every draft: **Approve**, **Edit** (reply to the bot's prompt with new text), **Reject**.

Commands: `/status`, `/manual`, `/auto`, `/pause`, `/resume`, `/discover`.

Switch to `/auto` only after about two weeks of drafts that needed no edits. Even in auto mode, replies that cite something outside the facts sheet or make a commitment still come to you.

## Safety rules built in

- No cold WhatsApp: the bot only answers people who replied or tapped the wa.me link in an email.
- Separate sending domain; daily cap per inbox; sends only on weekdays in business hours.
- "Stop", "not interested", unsubscribe headers and bounces suppress the contact forever.
- Cold sends pause by themselves when the 7-day bounce rate passes 3%.
- The AI never quotes prices, timelines or guarantees and may only claim what `facts.yaml` lists.
- No Google Maps scraping and no LinkedIn automation.
- You store personal data: check India's DPDP Act before going live.

## Layout

```
app/
  main.py          FastAPI: /health, WhatsApp webhook, /admin
  jobs.py          APScheduler jobs
  discovery.py     OpenStreetMap + Serper
  enrich.py        website reading, email finding
  outreach.py      scoring and first-email drafts
  mailer.py        SMTP sending, IMAP reading, caps, bounce guard
  conversation.py  the reply brain and reply sending
  policy.py        the policy gate (pure function, fully tested)
  whatsapp.py      Meta Cloud API
  notify.py        Telegram approvals, alerts, commands
  activity.py      live state, activity log, API usage log
  dashboard.py     numbers for the dashboard page
  static/          the dashboard page
  llm.py           picks Gemini or Claude, typed output, cost log
  gemini.py        Gemini calls: contact details removed, rate limit
  db.py            SQLite schema and helpers
```
