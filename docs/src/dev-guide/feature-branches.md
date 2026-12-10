# Working on a feature branch

A feature that several people build over several weeks gets its own branch. Each issue is merged into that branch through a pull request, and the finished feature goes to `main` in one reviewed pull request. Unfinished work stays out of `main` until the whole feature is ready to deploy.

## Which issues use a feature branch

The parent issue of a feature names its feature branch, the coordinator, and who reviews the release to `main`. The branch is named `feature/<feature>`, where `<feature>` is a short name such as `member-export`.

An issue without a parent, or whose parent names no feature branch, follows the normal flow: branch from `main` and open the pull request against `main`.

## Work on an issue

1.  Assign yourself to the issue before you start, so two people do not do the same work. If the issue is blocked by another open issue, wait for it or agree on the order with its assignee.
2.  Create your branch from an up-to-date feature branch. Name it `<feature>/<issue number>-<short description>`:

    ```bash
    git fetch origin
    git switch -c <feature>/<issue number>-<short description> origin/feature/<feature>
    ```

    Do not start the name with `feature/<feature>/`. Git cannot have a branch named `feature/<feature>` and branches below it at the same time.

3.  Open a draft pull request against the feature branch early, so others can see what is in progress:

    ```bash
    gh pr create --draft --base feature/<feature>
    ```

4.  Keep each pull request to one issue. If an issue turns out to be large, split it and say so in the issue.
5.  Before asking for review, format the code and run the tests for what you changed, as described in [Running tests](run-tests.md). Then mark the pull request as ready and request a reviewer.

## Review and merge

- A pull request needs an approval from someone other than the author, and CI must pass.
- CI runs on every pull request, whatever its base branch. The Stripe tests only get their keys for branches in the `makerspace/makeradmin` repository, not for branches in a fork. Ask a maintainer for write access if you need them to run.
- The author merges after approval, with **Squash and merge**. The pull request title becomes the commit subject, so write it in imperative mood, starting with a capital letter.
- Nobody pushes to the feature branch directly. Every change reaches it through a pull request.
- These rules are agreed in the team. GitHub only enforces them if a repository admin adds a ruleset for `feature/**` that requires an approved pull request and passing CI, and blocks force pushes.
- GitHub only closes an issue from "Closes #123" when the pull request is merged into `main`. Close the issue by hand when your pull request is merged into the feature branch, so the milestone shows the progress.

## Keep the feature branch up to date with `main`

- The coordinator merges `main` into the feature branch at least once a week, and before the release. This is a pull request from `main` to the feature branch, merged with **Create a merge commit**. A squash merge would copy the changes from `main` into one new commit and cause conflicts at the release.
- After that, update your own branch with `git merge origin/feature/<feature>`, or rebase it if no one has reviewed it yet.
- A change that has to reach `main` before the feature is released, such as a fix with its own deadline, branches from `main` and goes to `main`. The next merge of `main` brings it into the feature branch.

## Files that often conflict

- **Migrations** are numbered, and two branches can pick the same number. Before you merge, check the highest number in both the feature branch and `main`, and renumber your migration if needed. Never renumber a migration that is already on `main`, because production may have applied it.
    - A collision usually shows up when `main` is merged into the feature branch. The coordinator then renumbers the feature's migration and announces it in the feature's Slack thread.
    - Makeradmin records applied migrations by number only. A database that already ran the old number skips the migration from `main` that now has that number, and runs the renumbered one a second time, without an error. Anyone whose development database ran the old number must recreate it with `make clean-nuke` followed by `make firstrun`. This deletes all local data.
- **Generated locale files** are never merged by hand. Take either version, then regenerate them as described in `config/AGENTS.md`.
- **Lock files** (`uv.lock`, `package-lock.json`) are regenerated after the merge, not edited.

## Release the feature

1.  When the issues in the feature's milestone are closed, the coordinator merges `main` into the feature branch once more.
2.  The coordinator opens a pull request from the feature branch to `main`. It lists everything the person deploying needs to do, such as migrations, new `.env` keys and products to create.
3.  The reviewer named in the parent issue reviews it.
4.  It is merged with **Create a merge commit**. The history then keeps one commit per issue, which makes it easier to find which change caused a problem.
5.  GitHub deletes the feature branch after the merge. Production is updated by hand as usual.

## AI coding tools

AI coding tools are welcome. The author of a pull request is responsible for every line in it, whoever or whatever wrote it: read the whole diff, run the tests, and say in the pull request what you tested. Agents read `AGENTS.md`, which points them to this page.

## Questions and decisions

Ask questions in the feature's Slack thread. Write decisions about the code in the GitHub issue or the pull request, so they stay with the code.
