# Admin interface (`admin/`)

React 18 single-page app for staff. Built with webpack, styled with UIkit, served by nginx in production and by the webpack dev server under `make dev` (http://localhost:8009).

## Structure

- `src/app.jsx` is the entry point. It defines the navigation and mounts the route list of each section.
- Sections are folders: `Membership/`, `Sales/`, `Messages/`, `Quiz/`, `Statistics/`, `Settings/`, `boxTerminator/`. Each has a `Routes` file listing its pages. A new page is a component plus an entry in that file, and an entry in the navigation in `app.jsx` if it should appear in the menu.
- `src/gateway.ts` has `get`, `post`, `put` and `del` for API calls. They add the access token and show errors. Use them instead of calling `fetch`.
- `src/Models/` has client-side models built on `Base.ts` and `Collection.ts`, used by the older list and edit pages. Newer pages call the gateway from function components with hooks. Follow whichever the page you are changing already uses.
- `src/Components/` holds shared components, `src/Hooks/` shared hooks.
- `src/i18n/hooks.tsx` exports `useTranslation(namespace)`. `src/i18n/locales.ts` and `src/i18n/generated_locales/` are generated. Do not edit them.
- `../frontend_common/src` is shared with the member portal and imported as `frontend_common`.
- `dist/` holds static files that are committed (`index.html`, CSS, fonts). `dist/js/` is build output. Git ignores only `dist/js/app.js` and `app.js.map` there.

The global `config` (`config.apiBasePath`) is written to `dist/js/config.js` when the container starts. Under `make dev` that file appears in your checkout as untracked. Do not commit it.

## Conventions

- The code is a mix of JavaScript and TypeScript. Write new files in TypeScript (`.ts`, `.tsx`) as function components with hooks. Do not convert existing files unless the task is the conversion.
- `tsconfig.json` is strict, including `noUncheckedIndexedAccess` and `exactOptionalPropertyTypes`. Fix type errors properly; do not silence them with `any` or `@ts-ignore`.
- Put new user-facing text in `config/locales/*/admin/` and read it with `useTranslation`. Older pages have Swedish text inline; leave it unless the task is to translate it. See [../config/AGENTS.md](../config/AGENTS.md).
- Use UIkit classes (`uk-*`) for layout and styling, as the existing pages do. Do not add a CSS framework or component library.
- Formatting is prettier with a tab width of 4. Run `make format` from the repository root.

## Tests and checks

- Jest tests are in `__test__/` folders next to the code, named `*.test.js` or `*.test.tsx`.
- Run `npm --prefix admin run test` and `npm --prefix admin run eslint` from the repository root, or `make test-admin-js` for both. Install dependencies first with `npm --prefix admin ci --install-links=false`.
- ESLint only checks `.js` and `.jsx`. TypeScript files are type-checked by the webpack build, so watch the `admin` output of `make dev` for type errors.
- Add a Jest test for logic in models and utilities. Page components are mostly untested; do not add test infrastructure for them as part of other work.
