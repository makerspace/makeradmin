# Locales and message templates (`config/`)

Text shown to members and staff. Other makerspaces that run Makeradmin change this folder to fit their organisation, so keep organisation-specific text out of `locales/`.

## Locales

- `locales/<lang>/<module>/<namespace>.json5` holds the text. Languages are `en` and `sv`. Modules are `admin` (admin interface and API), `member_portal` (the `public/` site) and `common` (both).
- `en` is the default locale and defines the structure. Every key must exist in both languages with the same type, or the build fails.
- `locale_overrides/` has the same layout and replaces single keys. It holds what is specific to one makerspace, such as the name and address in `common/brand.json5`. Put text that only fits Stockholm Makerspace there, not in `locales/`.
- Plurals use i18next suffixes: `month_one`, `month_other`.
- `scripts/build_locales.py` turns these files into Python for the API and JSON plus TypeScript types for the two frontends. The output is committed. After any change here, run the `update-locales` skill and commit the regenerated files in the same commit.
- Under `make dev` the containers regenerate the files when a locale file changes.

Where each module is available:

| Code                      | Modules                   | How to read a key                                       |
| ------------------------- | ------------------------- | ------------------------------------------------------- |
| `api/` and templates here | `admin`, `common`         | `translate("namespace:key")` from `i18n.locales`        |
| `admin/`                  | `admin`, `common`         | `useTranslation("namespace")` from `src/i18n/hooks.tsx` |
| `public/`                 | `member_portal`, `common` | `useTranslation("namespace")` from `ts/i18n.tsx`        |

## Message templates

- `messages/<template>.subject.html` and `messages/<template>.body.html` are Jinja templates for one message. SMS templates have only a body.
- `<template>` is the value of a `MessageTemplate` member in `api/src/messages/models.py`. A new message needs the enum member and the template files.
- Email bodies extend `email_body_base.html`.
- Templates receive `member`, `public_url(path)`, `admin_url(path)`, `translate(key)`, `setting(key)`, and whatever keyword arguments the caller passes to `send_message`.
- Use `translate("brand:makerspace_name")` and the other `brand` keys instead of writing the makerspace's name, address or email into a template.
- Prettier skips this folder. Keep the existing indentation by hand.
