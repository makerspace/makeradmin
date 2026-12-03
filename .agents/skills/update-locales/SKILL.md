---
name: update-locales
description: Add or change translated text in Makeradmin and regenerate the committed locale files for the API, the admin interface and the member portal. Use when adding user-facing text, editing files under config/locales or config/locale_overrides, or when generated locale files are out of date or fail a build.
---

# Update locales

Text lives in `config/locales/<lang>/<module>/<namespace>.json5`. Generated copies are committed in `api/src/i18n/`, `admin/src/i18n/` and `public/ts/`. They must be regenerated and committed together with the source change.

## Steps

1. Pick the module: `admin` for the admin interface and the API, `member_portal` for the `public/` site, `common` for both.
2. Add or change the key in the `en` file and in the `sv` file. Both languages need the same keys with the same types. A new namespace is a new file with the same name in both languages.
3. Regenerate from the repository root (needs `uv`):

    ```bash
    .agents/skills/update-locales/build.sh
    ```

4. Check `git status`. Only the source files you edited and the generated files should have changed. Never edit the generated files by hand.
5. Use the key in code:
    - API and message templates: `translate("namespace:key")` from `i18n.locales`
    - `admin/`: `const { t } = useTranslation("namespace")` from `src/i18n/hooks.tsx`
    - `public/`: `const { t } = useTranslation("namespace")` from `ts/i18n.tsx`
6. Commit the source and generated files in the same commit.

## Notes

- If the script prints an error, it names the key that is missing or has the wrong type in one language. Fix the source file and run it again.
- Plurals use i18next suffixes, for example `month_one` and `month_other`.
- Text that is specific to one makerspace (name, address, email) goes in `config/locale_overrides/`, not in `config/locales/`.
- Under `make dev` the containers regenerate these files on change. Still run the script before committing, so all three outputs are current.
