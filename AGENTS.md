# Repository Guidelines

AI-native question bank system. Backend: FastAPI + SQLAlchemy (async) + ChromaDB. Frontend: Nuxt 4 SPA + Vue 3.5 + TypeScript + Tailwind v4.

## Project Structure

- `backend/app` — FastAPI source, organized by `api`, `models`, `schemas`, `crud`, `services`, `core`, `db`.
- `backend/tests` — pytest suite mirroring backend modules.
- `backend/alembic` — database migrations.
- `frontend/app` — Nuxt pages, components, composables, and stores.
- `frontend/public`, `backend/static`, `backend/uploads` — static assets and uploads.
- `docs` — VitePress documentation site.

## Commands

Backend (run from `backend/`):

```bash
uv sync                                  # install dependencies
uv run alembic upgrade head              # apply migrations
uv run fastapi dev app/main.py           # start API server
uv run python -m app.worker              # start background worker
uv run pytest                            # run tests
uv run alembic revision --autogenerate -m "msg"  # create migration
```

Frontend (run from `frontend/`):

```bash
pnpm install     # install dependencies
pnpm dev         # start dev server
pnpm build       # production build
pnpm test        # run Vitest once
pnpm generate    # static SPA generation
```

Orchestration shortcuts live in `backend/justfile` (`just test`, `just migrate`, `just package`).

## Coding Style

Backend (Python):

- Use type annotations throughout (`typing.List`, `typing.Optional`).
- Use SQLAlchemy 2.0 async syntax: `select(Model).where(...)` via `AsyncSession`.
- Extend `app/crud/base.py:CRUDBase` for new CRUD.
- Add dependencies with `uv add <package>`.

Frontend (Vue/TypeScript):

- Use `<script setup lang="ts">`; prefer `ref` over `reactive`.
- Validate forms with `zod` + `vee-validate`; style with Tailwind utility classes.
- Use `lucide-vue-next` icons and the `useAPI` composable for API calls.

## Testing

- Backend: `pytest` with `pytest-asyncio` (`asyncio_mode = "auto"`).
- Frontend: `vitest`.
- Name tests descriptively (`test_<module>_<behavior>`); place backend tests in `backend/tests/`.
- Add tests for new behavior; run `uv run pytest` before committing.

## Commit & PR Guidelines

- Follow Conventional Commits (`feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`), optionally with scope: `fix(import): ...`.
- Include Alembic migrations with schema changes; attach screenshots for UI changes.
- PR descriptions should cover motivation, approach, and verification steps.

## Security

- Never commit secrets; copy `.env.example` and set real values (generate keys with `openssl rand -hex 32`).
- Report security vulnerabilities privately to maintainers, never in public issues.
