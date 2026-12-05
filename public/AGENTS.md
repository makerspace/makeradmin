# Member portal and webshop (`public/`)

The site members use: login, member page, webshop, registration, quizzes, receipts. Under `make dev` it runs at http://localhost:8011.

A small Flask app serves one HTML page per view. Each page loads a script built from `ts/` that renders the view with Preact and calls the API from the browser.

## Structure

- `src/public.py` is the Flask app. It has no database access and no business logic; it only renders templates. Routes are grouped in `Section` blueprints such as `shop` and `member`.
- `src/templates/` holds the Jinja pages. A page includes the shared assets through `{{ STATIC }}` and loads its own script from `{{ STATIC }}/js/<name>.js`.
- `ts/` holds one entry file per page, plus shared code: `common.ts` (API calls with `ajax`, login, helpers), `sidebar.tsx`, `i18n.tsx`.
- `webpack.config.js` lists every entry file. A script that is not listed there is not built.
- `scss/style.scss` is compiled to `static/style.css`, which is ignored by git.
- `static/uikit*` are vendored files. Do not edit them.
- `ts/locales.ts` and `ts/generated_locales/` are generated. Do not edit them.
- `../frontend_common/src` is shared with the admin interface and imported as `frontend_common`.

## Adding a page

1. Add a route in `src/public.py` that renders a new template.
2. Add the template in `src/templates/`, copied from a similar page.
3. Add the entry file in `ts/` and list it under `entry` in `webpack.config.js`.
4. Put its text in `config/locales/*/member_portal/`.

## Conventions

- TypeScript with Preact. `react` and `react-dom` are aliased to `preact/compat`, so React libraries work, but import from `preact` in new code as the existing files do.
- Read text with `useTranslation(namespace)` from `ts/i18n.tsx`. See [../config/AGENTS.md](../config/AGENTS.md).
- Members use this site on phones. Check new layouts at a narrow width.
- Payment forms use Stripe Elements loaded from `js.stripe.com`. Card data must never pass through Makeradmin code or be logged.
- Formatting is prettier with a tab width of 4. Run `make format` from the repository root.

## Tests

There are no unit tests here. The portal is covered by the Selenium tests in `api/src/systest/public`, which run as part of `make test`. Type errors show in the `public` output of `make dev` and fail the image build.
