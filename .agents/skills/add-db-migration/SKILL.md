---
name: add-db-migration
description: Add a database migration to Makeradmin - a numbered SQL file in api/src/migrations plus the matching SQLAlchemy model change. Use when adding, changing or removing a table, column, index or enum value, when a models.py file under api/src changes, or when existing rows need to be rewritten.
---

# Add a database migration

Migrations are plain MySQL files in `api/src/migrations/`. `api/src/init_db.py` applies the ones that have not run yet every time the `api` container starts, in production too. There are no down migrations.

## Steps

1. Find the highest existing number with `ls api/src/migrations | tail -1`. Name the new file `NNNN_short_description.sql` with the next number, four digits.
2. Write the SQL for MySQL. Start with a `--` comment line that says what the migration does. Copy the style of a recent migration for table options.
3. Change the model in the module's `models.py` so it matches the SQL: column types, nullability, defaults, enum values.
4. Run `make test` from the repository root. The test database is created from the migrations and the unit tests create tables from the models, so this checks both.
5. In the pull request, say that the change includes a migration. If it deletes or rewrites data, say that too.

## Rules the runner enforces

- Numbers must run from 0001 without gaps or duplicates. If they do not, the `api` container fails to start. When `main` gets a new migration while your branch is open, renumber yours.
- Statements are split on `;`. Do not put a `;` inside a string literal, and do not use stored procedures or `DELIMITER`.
- A line is a comment only when it starts with `--`. Do not put `--` comments at the end of a SQL line.

## Keep it safe to deploy

- Never edit, rename or renumber a migration that is already on `main`. Applied migrations are recorded by number and are not run again, so the change would never reach existing databases.
- MySQL commits each DDL statement immediately. A migration that fails halfway leaves the earlier statements applied and needs manual repair. Keep each migration small.
- Prefer changes that old code can run against: add a nullable column or one with a default, add a table, add an enum value. Then a rollback of the code does not need a database restore.
- To remove or rename a column, first ship the code that stops using it. Drop the column in a later migration.
