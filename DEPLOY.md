# Deploying the dashboard (Vercel) and backend (Railway)

The dashboard (`frontend/`) is a static site on Vercel. It talks to the
FastAPI backend on Railway. Everything stays in paper-trading mode.

## How access works

| What | Who can use it |
|---|---|
| Read-only API (`GET /api/...`), the dashboard's data | Anyone with the URL |
| Control actions: scan, simulate trade, settle, start, stop, **reset** | Only requests carrying the admin key (`X-Admin-Key` header) |
| Browser requests from other websites | Refused (CORS allowlist) |

- If `ADMIN_API_KEY` isn't set on the server, or is shorter than 24
  characters, control actions are **disabled for everyone**.
- The key is **never** put in Vercel or the dashboard's code. Anything in a
  `VITE_*` variable is published in the site's JavaScript. You type the key
  into the dashboard when you first press a control button (or click
  **Locked**). It's kept only in that browser tab and cleared when the tab
  closes, or when the server rejects it.

## Order of operations

Do not make the dashboard public until steps 1–4 are done. Until the
locked-down backend is live, anyone could use the control buttons.

### 1. Generate an admin key (on your computer)

```
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Keep it in a password manager. Don't paste it in chat, commit it, or put it
in Vercel.

### 2. Pick the Vercel project name now

The production URL will be `https://<project-name>.vercel.app`. Choose a
name in step 5's form, check it's free, and use that URL below.

### 3. Set Railway variables (Railway → your service → Variables)

| Variable | Value |
|---|---|
| `ADMIN_API_KEY` | the key from step 1 |
| `ALLOWED_ORIGINS` | `https://<project-name>.vercel.app` (comma-separate if you add more, e.g. a custom domain) |

These have no effect until the backend code from this branch is on the
branch Railway deploys (currently `main`). Merging is a separate decision.

### 4. Check the live backend (after Railway redeploys)

```
# Read-only: should return {"status":"healthy"}
curl https://web-production-83ef3ec6.up.railway.app/api/health

# Control without a key: must return 401 (or 503 if ADMIN_API_KEY isn't set)
curl -i -X POST https://web-production-83ef3ec6.up.railway.app/api/bot/stop
```

If the second command returns **200**, the protection isn't live. Stop and
don't publish the dashboard.

### 5. Deploy the dashboard on Vercel (dashboard, no tokens)

1. vercel.com → **Add New… → Project**
2. Import the GitHub repo `cjbabby/polymarket-kalshi-weather-bot`
3. **Project Name:** the name from step 2
4. **Root Directory:** `frontend` (click Edit and select it)
5. Framework preset: Vite (detected). Build and output settings come from
   `frontend/vercel.json`; leave the defaults.
6. **Environment Variables:** add
   `VITE_API_URL` = `https://web-production-83ef3ec6.up.railway.app`
   (no trailing slash, no `/api`). Add nothing else: never the admin key.
7. **Production Branch:** Vercel uses the repo's default branch (`main`) by
   default. Change it under Settings → Git if you want another branch.
8. **Deploy.**

If Vercel gave a different URL than planned, put that exact URL in
Railway's `ALLOWED_ORIGINS` and let Railway restart.

### 6. Use it

Open the Vercel URL. Data loads without a key. Click **Locked** (or any
control button) and enter the key. Click **Unlocked** to forget it in that
tab.

## Cost

- **Vercel:** the free Hobby plan covers a static site like this. Hobby is
  meant for personal, non-commercial use; check Vercel's terms if that
  changes.
- **Railway:** this change doesn't add any services or usage. Railway's
  pricing for an always-on backend is on your Railway account's usage page;
  check it there. The backend runs a scheduler around the clock.
- No other paid services are used.

## Known limitations

- **Trading data is public.** Anyone with either URL can read the bot's
  data (signals, trades, P&L). Making reads private too would need login or
  a key for every request; ask if you want that.
- **Vercel preview deployments** get their own URLs, which aren't in
  `ALLOWED_ORIGINS`, so their data won't load. Only production will.
- **`/docs`** (the API explorer) stays reachable. Its control actions still
  need the key.
- **Database persistence on Railway:** if the backend uses its default
  SQLite file and the service has no Railway volume, the database is wiped
  on every redeploy. Check whether `DATABASE_URL` points at a Railway
  Postgres database or a volume path.
