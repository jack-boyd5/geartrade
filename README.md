# GearTrade

Swipe-to-trade marketplace for cars. Swipe through listings and say whether you'd **trade** for a car or **buy** it. Then chat with the owner in real time once you're connected. Dealers get their own dashboard for managing inventory and leads.

One Python server (FastAPI + PostgreSQL) serves everything:

| URL | What |
|---|---|
| `/` | The main app (phone-friendly web app) |
| `/dealer` | Dealer dashboard |
| `/api/...` | JSON API (the phone app will use this too) |
| `/docs` | Interactive API docs, generated automatically |

## How matching works

- **Buy** (💰 Buy it): you're connected with the seller immediately. Buyers don't need a car of their own. The seller sees you in Matches as "Wants your …".
- **Trade** (🔄 Trade for it): you're connected once the owner also likes one of *your* cars.
- Chat is only possible between connected users.

## Run it on your Mac

1. Install **Postgres.app** from <https://postgresapp.com>, open it, and click **Initialize** (one time).
2. In Terminal:
   ```bash
   cd ~/Documents/"car app"/geartrade
   chmod +x start.sh   # first time only
   ./start.sh
   ```
3. Open <http://localhost:8000>. Sign up, or log in as a sample user: `alexracing` / `password123`.

The first run sets everything up and loads 8 sample users and 12 sample cars.

## Check that everything works

With the server running, in a second Terminal window:

```bash
cd ~/Documents/"car app"/geartrade && source .venv/bin/activate
pip install httpx websockets
python tests/smoke_test.py                       # tests your local copy
python tests/smoke_test.py https://your-live-url # tests the live site
```

It runs 48 checks covering sign-up, listings, photo uploads, swiping, matching, chat (including live WebSocket chat), profiles and permissions.

## Put it online (Railway)

The project is set up for [Railway](https://railway.com). Its `Procfile` tells Railway how to start the server. Use a fresh account; sign up with email so it isn't tied to a GitHub login.

1. Create a new project. Choose **Deploy from GitHub repo** (after you push this to your new GitHub account) or use the Railway CLI with `railway up` from this folder.
2. In the project, choose **+ New → Database → PostgreSQL**. In the web service's **Variables**, add `DATABASE_URL` and set it to the Postgres service's `DATABASE_URL` reference.
3. Add a **Volume** to the web service mounted at `/data`, and add the variable `UPLOAD_DIR=/data/uploads`. Without this, uploaded photos are wiped on every deploy.
4. Under **Settings → Networking**, choose **Generate Domain**. That's your public URL.
5. Optional: fill the live database with sample cars by running `DATABASE_URL=<the public Postgres URL> python seed.py` once. Skip this if you want real listings only.

Render, Fly.io or any host that runs Python and offers Postgres works the same way. The start command is in `Procfile`, and the settings are in `.env.example`.

## Live setup (current)

- **Server + database:** Railway project `pleasing-victory` → <https://web-production-4615d.up.railway.app> (also serves the app itself at `/` and `/dealer`). Deploys automatically when you push to `main` on GitHub.
- **Stakeholder links (Netlify, team "geartrade"):** `spontaneous-meringue-49bd97.netlify.app` and `gleaming-creponne-7ab85c.netlify.app`. These are drag-and-drop uploads of `netlify/` (built from the two HTML pages with `window.GEARTRADE_API_ORIGIN` pointing at the Railway server). To update them, run `python build_netlify.py` and drag the `netlify` folder onto the site's **Deploys** page.
- Railway variable `ALLOWED_ORIGINS` must list the Netlify URLs, or those pages fall back to demo mode.

## Next: the phone app (Expo)

The API is ready for a React Native / Expo app:

- Sign up or log in at `POST /api/auth/signup` / `POST /api/auth/login`. Each returns a `token`. Send it as `Authorization: Bearer <token>` on every other request.
- Photo paths starting with `/uploads/...` are relative. Prefix them with the server URL.
- Live chat: `wss://<server>/ws/chat/<token>`. Send `{"type":"message","receiver_id":…,"content":…}`.
- During development, add the Expo dev server's address to `ALLOWED_ORIGINS`. The native app itself doesn't need it.
- Every endpoint is described at `/docs` on the running server.

## Files

| File | Purpose |
|---|---|
| `api_backend.py` | The whole server: database setup, API, chat, serving the pages |
| `geartrade.html` | Main app |
| `dealer-dashboard.html` | Dealer dashboard |
| `seed.py` | Loads sample users and cars |
| `start.sh` | One-command local start |
| `tests/smoke_test.py` | End-to-end test |
| `Procfile`, `nixpacks.toml`, `requirements.txt` | Deployment config |
