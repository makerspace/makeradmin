---
name: open-pr
description: Prepare and open a pull request against makerspace/makeradmin - format, run the right tests, review the diff, commit, and write a short bullet-list description. Use when the developer asks to open, create, raise or update a pull request, or asks whether a branch is ready for review.
---

# Open a pull request

Push and open the pull request only when the developer has asked for one. Never push to `main` or to a feature branch.

The base branch is `main`, unless the issue's parent issue names a feature branch. Then the base is that feature branch, as described in `docs/src/dev-guide/feature-branches.md`. Below, `<base>` means that branch.

## Before opening

1. Work on a branch created from an up-to-date `<base>`. A workflow pushes formatting commits to `main`, so pull first.
2. Format. With the virtual environment active, run `make format`. Without it:

    ```bash
    uv run ruff format . && uv run ruff check --fix && npx prettier --write --cache .
    ```

3. Run the tests for what changed:

    | Changed                                               | Run                        |
    | ----------------------------------------------------- | -------------------------- |
    | `api/`, `public/`, `docker-compose*.yml`, a migration | `make test`                |
    | `admin/`                                              | `make test-admin-js`       |
    | `config/locales`, `config/locale_overrides`           | the `update-locales` skill |
    | `docs/`                                               | `make dev-docs` and look   |

4. Read the full diff against `<base>`. Remove unrelated changes, debug output and commented-out code. Check that no `.env` values, database dumps or files under `data/` are included.
5. Commit. Subject in imperative mood starting with a capital letter; body says what and why. Formatting-only changes go in their own commit.

## Title and description

The title is the change in imperative mood, like a commit subject: "Make it possible to retake quizzes". No prefixes or emoji.

The description is short. One sentence on what the change does and why, then bullets. Leave out sections that do not apply.

```markdown
<One sentence: what this changes and why.> Fixes #<issue>.

- <change>
- <change>

**Deploy notes**

- <new `.env` key, migration that deletes or rewrites data, base image or compose change>

**Tested**

- <what was run, and what was not>
```

- Describe the result, not the steps taken to get there.
- No paragraphs of background, no restating the diff file by file.
- Add a screenshot for a visible change in `admin/` or `public/`.
- Say plainly if something is untested, for example Stripe flows when no test keys were available.
- Include "Deploy notes" only when the person deploying has to do or know something. The `deploy` skill lists what counts.

## Open it

```bash
gh pr create --base <base> --title "<title>" --body-file <file>
```

Add the labels that fit from the repository's existing ones, such as `admin`, `public` or `docs`.

CI then runs the formatting checks, `make test`, the admin tests, a `firstrun` smoke test and the docs build. The Stripe job only has keys for branches in the main repository, not for forks.
