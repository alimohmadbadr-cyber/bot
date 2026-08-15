# SSE Academy Telegram Bot

Production-minded starter bot for an educational academy. It stores data in SQLite, keeps secrets in `.env`, and restricts every administrative action by Telegram user ID.

## Run locally

1. Install Python 3.11 or later.
2. Create and activate a virtual environment.
3. Install packages: `pip install -r requirements.txt`
4. Copy `.env.example` to `.env`, then set `BOT_TOKEN` and your numeric `ADMIN_IDS`.
5. Run: `python bot.py`

For deployment, keep `.env` or platform secrets outside source control, use a persistent disk for `academy.db`, and run one bot process only. For multi-instance deployments, replace SQLite with PostgreSQL.

## Docker deployment

After creating `.env`, run `docker compose up -d --build`. The Compose configuration stores the SQLite database in a named persistent Docker volume.

## Included features

- Student browsing by grade, subject, and content type.
- Admin-only content creation and deletion.
- Teacher applications with admin approval/rejection.
- Admin-only student creation, search, and teacher association.
- Persistent SQLite data and collision-safe public IDs.
- `/cancel` to leave any active form.
