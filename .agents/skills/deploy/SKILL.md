---
name: deploy
description: Explain, plan or review a production deploy of Makeradmin - what happens on merge, what a change needs on the server, the server steps, verification and rollback. Use when the developer asks how to deploy or release, what a change requires in production, how to roll back, or about backups, the server .env file, database engine upgrades or base image updates.
---

# Deploy to production

Merging to `main` does not deploy the application. It publishes the docs site and runs the auto-formatter. Production is updated by a maintainer on the server.

Your part is to advise: work out what the deploy needs, give the developer the steps, and point out risks. Do not connect to the server or run `start.sh`, `restart.sh`, `db_restore.py`, `db_upgrade.py` or `fetch_prod_db.py` yourself.

These steps follow the scripts in the repository. Ask a maintainer if the server setup may have changed.

## What a deploy needs

List what changed since the last deploy with `git log --stat <deployed-commit>..origin/main` and check for:

| Changed                                                                      | Consequence                                                                                                      |
| ---------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `api/src/migrations/`                                                        | Applied when `api` starts. Cannot be undone without a restore. Take a backup first                               |
| `environment:` in `docker-compose.yml`, `create_env.py`, `service/config.py` | New or renamed keys must be added to `.env` on the server by hand. `create_env.py` leaves an existing file alone |
| `Dockerfile`s, `docker-compose*.yml`, `data/mysql_conf/`                     | Longer build. A new MySQL image version needs `db_upgrade.py`, not a plain restart                               |
| `pyproject.toml`, `uv.lock`, `package-lock.json`                             | Longer build                                                                                                     |
| `config/locale_overrides/`, `config/messages/`                               | Text members see changes. Check that the server has no local edits that `git pull` would conflict with           |
| `api/src/shop/`                                                              | Production uses live Stripe keys. Check a purchase and the webhook after deploying                               |
| New constant in `ALL_PERMISSIONS` in `service/api_definition.py`             | Registered when `api` starts, but no group has it. Add it to the admins group in the admin interface             |

## Steps on the server

Run in the repository checkout on the server.

1. Check that CI is green on the commit being deployed.
2. Note the commit that is running now, for a rollback: `git rev-parse HEAD`.
3. Back up the database: `python3 db_backup.py`. It writes `data/db_backup/db_<timestamp>.sql`.
4. `git pull`
5. Add any new keys to `.env`.
6. `./restart.sh`. It builds the images, stops the stack, starts it with `docker-compose.yml` plus `docker-compose.prod.yml`, connects `api`, `admin` and `public` to the `makeradmin-bridge` network, and restarts the `reverse-proxy` container. The site is down between the stop and the start.

## Verify

- `docker compose ps` shows `api`, `admin`, `public`, `message-dispatcher`, `accessy-syncer`, `db2` and `redis` running.
- `docker compose logs api` shows each new migration as `migrations, applying NNNN_...` with no error after it.
- The API root URL returns `{"status": "ok"}`.
- The admin interface and the member portal load, and login works.
- `docker compose logs message-dispatcher` shows no repeating errors.

## Roll back

- Code only: `git checkout <commit noted in step 2>`, then `./restart.sh`. This leaves the checkout without a branch, so run `git checkout main` before the next deploy's `git pull`.
- A migration that only added tables, columns or enum values can stay; the older code ignores them.
- A migration that removed or rewrote data needs `python3 db_restore.py <backup file>`. This replaces the whole database, so everything written since the backup is lost. Raise this before the deploy, not after.

## Related tasks

- MySQL image upgrade: `db_upgrade.py` is interactive. It backs up, deletes the database volume, and restores. Read it before running it, and plan for downtime.
- Base images are pinned by digest. `scripts/update-docker-images.py` updates the digests in the Dockerfiles and compose files. Do it in its own pull request.
- `fetch_prod_db.py` copies the production database to a local machine. It contains members' personal data: only for maintainers with server access, and the dump must not be committed or shared.
- Files under `data/db_backup/` are not ignored by git. Do not add them to a commit.
