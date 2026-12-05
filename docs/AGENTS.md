# Documentation site (`docs/`)

MkDocs with the Material theme. Pushing to `main` publishes it to docs.makeradmin.se through the `documentation.yml` workflow. Pull requests only build it.

- Pages are Markdown files in `src/`, split into `dev-guide/` for developers and `admin-guide/` for staff who use the admin interface.
- A new page must be added to `nav` in `mkdocs.yml`, or it will not appear in the menu.
- Images go in `src/images/`.
- Preview with `make dev-docs` from the repository root, then open http://localhost:8000.
- `README.md` in the repository root repeats parts of the developer guide. When setup or test instructions change, update both.
- Write for the reader of that guide. The admin guide is for non-developers: describe what to click and what happens, without code or internals.
