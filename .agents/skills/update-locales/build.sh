#!/bin/sh
# Regenerates the committed locale files from config/locales and config/locale_overrides.
# Uses the same arguments as the Dockerfiles, with paths relative to the repository root.
set -e
cd "$(git rev-parse --show-toplevel)"

build() {
    uv run --quiet scripts/build_locales.py \
        --locale-path=config/locales \
        --locale-override-path=config/locale_overrides \
        --default-locale=en \
        "$@"
}

build --output-py=api/src/i18n --modules admin common

build --output-json=admin/src/i18n/generated_locales \
    --output-ts-type-definitions=admin/src/i18n/locales.ts \
    --modules admin common

build --output-json=public/ts/generated_locales \
    --output-ts-type-definitions=public/ts/locales.ts \
    --modules member_portal common

echo "Locale files regenerated."
