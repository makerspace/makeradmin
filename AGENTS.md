# Makeradmin

Member management system for makerspaces, run in production by Stockholm Makerspace. It covers the member register, a member portal with a webshop (Stripe), quizzes, door access sync (Accessy), and email, SMS and Slack messages.

## Layout

| Path                               | What it is                                                                                         | Instructions                         |
| ---------------------------------- | -------------------------------------------------------------------------------------------------- | ------------------------------------ |
| `api/`                             | Flask and SQLAlchemy backend, SQL migrations, message dispatcher, Accessy syncer, all Python tests | [api/AGENTS.md](api/AGENTS.md)       |
| `admin/`                           | React admin interface (webpack, mixed JavaScript and TypeScript)                                   | [admin/AGENTS.md](admin/AGENTS.md)   |
| `public/`                          | Member portal and webshop: pages served by Flask, behaviour in Preact and TypeScript               | [public/AGENTS.md](public/AGENTS.md) |
| `frontend_common/`                 | TypeScript shared by `admin/` and `public/`, imported as source. It has no build step or tests     |                                      |
| `config/`                          | Locale source files and message templates                                                          | [config/AGENTS.md](config/AGENTS.md) |
| `docs/`                            | MkDocs site published at docs.makeradmin.se                                                        | [docs/AGENTS.md](docs/AGENTS.md)     |
| `scripts/`, root `*.py` and `*.sh` | Operations scripts: `.env` creation, database backup and restore, production start and restart     | See "CI and deployment" below        |
| `docker-compose*.yml`, `Makefile`  | Service definitions. `dev`, `test` and `prod` files are overlays on `docker-compose.yml`           |                                      |

Before changing files in a component, read its instruction file. Each one is short and only covers that component.

## Commands

Run from the repository root.

| Command                                   | What it does                                                                                      |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `make init`                               | Install Python (`uv sync`) and npm dependencies                                                   |
| `make firstrun`                           | Create `.env`, build images, create the database, and optionally an admin user and fake data      |
| `make dev`                                | Run everything with live reload. Admin on :8009, API on :8010, member portal on :8011             |
| `make test`                               | Build test images and run all Python unit and system tests in Docker against a throwaway database |
| `PYTEST_ADDOPTS='-k test_name' make test` | Run a subset of the Python tests                                                                  |
| `make test-admin-js`                      | ESLint and Jest for `admin/`                                                                      |
| `make format`                             | ruff, prettier and the pre-commit hooks. CI rejects unformatted code                              |

Python tests do not run on the host: importing the API code needs the `redis` host and a log directory that only exist in the containers. Use `make test`.

## Working rules

- Make the smallest change that solves the task. Follow the pattern the neighbouring code uses.
- Do not add abstractions, configuration options, dependencies or layers the task does not need. Do not build for requirements nobody has stated.
- Do not refactor or reformat code that is unrelated to the task.
- Text shown to users goes in `config/locales`, in both `en` and `sv`. See [config/AGENTS.md](config/AGENTS.md).
- Never edit generated locale files by hand: `api/src/i18n/`, `admin/src/i18n/generated_locales/`, `admin/src/i18n/locales.ts`, `public/ts/generated_locales/`, `public/ts/locales.ts`. They are committed, so regenerate them with the `update-locales` skill.
- A database schema change needs a numbered SQL migration. Use the `add-db-migration` skill.
- Python dependencies live in `pyproject.toml` and `uv.lock`. The images install from those; `requirements.txt` and `api/requirements.txt` are not used by any build.
- npm dependencies: install with `npm ci --install-links=false`. Change `package.json` and `package-lock.json` together.
- `.env` is generated and gitignored. Never commit it or print its values. Never use live Stripe keys in development or tests.
- Do not run these unless the developer asks for it by name: `make clean-nuke`, `db_restore.py`, `db_upgrade.py`, `fetch_prod_db.py`, `start.sh`, `restart.sh`. They delete data or act on production.

## Commits and pull requests

- Commit subject: imperative mood, starts with a capital letter. The body says what changed and why. Keep formatting changes in their own commit. Full rules are in [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md).
- Branch from an up-to-date `main`. A workflow pushes "Auto-fix formatting" commits to `main`, so pull before branching.
- Exception: when the issue's parent issue names a feature branch, branch from that feature branch and open the pull request against it. Never push to a feature branch directly. See [docs/src/dev-guide/feature-branches.md](docs/src/dev-guide/feature-branches.md).
- Pull request descriptions are short: one sentence on what the change does and why, then a bullet list. No long prose. Use the `open-pr` skill.

## CI and deployment

- Every pull request runs formatting checks (ruff, prettier), `make test`, the admin Jest and ESLint jobs, a `firstrun` smoke test and a docs build.
- Merging to `main` does not deploy the application. It publishes the docs site and runs the auto-formatter.
- Production is updated by hand on the server with `git pull` and `./restart.sh`. Migrations apply when the `api` container starts.
- When a change needs something from the person deploying (a new `.env` key, a migration that rewrites data, a base image change), say so in the pull request. The `deploy` skill has the checklist and the server steps.

## Skills

Repeated tasks have step-by-step skills in `.agents/skills/<name>/SKILL.md`. `.claude/skills` is a symlink to the same folder.

| Skill              | Use it when                                                        |
| ------------------ | ------------------------------------------------------------------ |
| `add-db-migration` | A model or table changes                                           |
| `update-locales`   | Adding or changing translated text                                 |
| `open-pr`          | Preparing and opening a pull request                               |
| `deploy`           | Planning a production deploy, or judging what a change needs there |
