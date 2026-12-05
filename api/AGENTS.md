# API (`api/`)

Flask app (`src/api.py`) served by gunicorn. Python 3.11, SQLAlchemy 2.0, MySQL, Redis as a cache. The same image runs three containers: `api`, `message-dispatcher` (`dispatch_messages.py`) and `accessy-syncer` (`accessy_syncer.py`).

## Structure

- `src/services.py` registers each module's `service` blueprint under a URL prefix. A new module must be added there.
- A module such as `src/member/` has an `__init__.py` that creates `service = InternalService(name="member")` and imports its views, `models.py` for SQLAlchemy models, `views.py` for routes, other files for logic, and `test/` for unit tests.
- `src/service/` is the shared framework: routing and permissions (`internal_service.py`), request arguments and permission names (`api_definition.py`), generic CRUD (`entity.py`), errors, configuration and the database session.
- `src/migrations/` holds numbered SQL migrations. `init_db.py` applies them every time the `api` container starts.
- `src/test_aid/` holds test base classes and factories. `src/systest/` holds tests that need the running stack.
- `src/i18n/` is generated. Do not edit it.
- `src/shop/` handles payments. Read [src/shop/AGENTS.md](src/shop/AGENTS.md) before changing it.

Imports are relative to `src/`, for example `from service.db import db_session`.

## Routes

- Declare a route with `@service.route(path, method=GET, permission=...)`. `permission` is required: `PUBLIC`, `USER`, or a permission constant from `service/api_definition.py`.
- Declare request parameters as keyword arguments with an `Arg(converter)` default. They are read from the query string, form data or JSON body and validated.
- Return plain data. The decorator wraps it as `{"status": "ok", "data": ...}` and commits `db_session`. Do not commit inside a view.
- Report failures by raising a class from `service/error.py` (`NotFound`, `UnprocessableEntity`, `Forbidden`). Do not build error responses by hand.
- For list, create, read, update and delete on a model, define an `Entity(Model, ...)` and call `service.entity_routes(...)`. See `membership/views.py`.
- A new permission is a constant in `service/api_definition.py` that is also added to `ALL_PERMISSIONS`. The `api` container registers it at startup, but no group has it yet. On an existing install, an admin adds it to the admins group in the admin interface, on the group's "Behörigheter" (permissions) tab. Do not suggest `make firstrun` for this: it is for new development setups, and its prompts default to adding fake members and transactions. Mention the new permission in the pull request. Service accounts and their permissions are in `core/service_users.py`.

## Models and migrations

- Models use `Mapped[...]` and `mapped_column`. A module either defines its own `Base` in `models.py` or imports the one from `membership.models`, as `tasks`, `quiz` and `storage` do.
- A schema change is two edits: the model and a new SQL migration. Unit tests create tables from the models in SQLite. Production and system tests create them from the migrations in MySQL. If the two disagree, one of the test types passes while the other environment is broken. Use the `add-db-migration` skill.

## Configuration

- Read settings with `config.get("NAME")` from `service/config.py`. Values come from the environment, then `.env`, then the defaults in that file.
- A new variable needs three edits: a default in `service/config.py`, an entry under `environment:` in `docker-compose.yml` for every service that reads it (containers only receive the variables listed there), and an entry in `create_env.py` if new installs should get it. Mention the variable in the pull request, because existing `.env` files have to be edited by hand.

## Messages

`send_message(MessageTemplate.X, member, ...)` in `messages/message.py` queues a row. The dispatcher container sends it by email, SMS or Slack. Templates are in `config/messages`. See [../config/AGENTS.md](../config/AGENTS.md).

## Tests

- Unit tests are `<module>/test/*_test.py`. Use `FlaskTestBase` with `models = [...]` when the test needs a database. It gives an in-memory SQLite database and factories such as `self.db.create_member()`. Use `TestBase` for pure logic.
- System tests are in `systest/api` (`ApiTest`, for example `self.api.get(url).expect(200)`) and `systest/public` (Selenium). They only run inside Docker.
- `pytest.ini` turns warnings into errors.
- Run tests from the repository root with `make test`. Narrow the run with `PYTEST_ADDOPTS='-k test_name' make test`. `WAIT_FOR_DEBUGGER=1 make test` waits for a debugpy client on port 5678.
- Add or update a unit test for changed logic. Add a system test when the change is in how a route, permission or page behaves end to end.

## Style

- `ruff format` with a 120 character line, imports sorted by ruff. Run `make format`.
- Add type hints to new functions. `mypy.ini` is strict, but mypy is not run in CI and older code is not fully typed. Do not add types to code you are not otherwise changing.
