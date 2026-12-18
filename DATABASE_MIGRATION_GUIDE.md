# Database Migration & Backup Guide

## 1. Alembic Schema Migrations

- **Upgrade to latest schema:**
  ```powershell
  python -m alembic upgrade head
  ```
- **Check current revision:**
  ```powershell
  python -m alembic current
  ```
- **Downgrade one revision (when safe):**
  ```powershell
  python -m alembic downgrade -1
  ```
- **Generate a new migration after editing ORM models:**
  ```powershell
  python -m alembic revision --autogenerate -m "describe_change"
  ```

## 2. Backup & Restore

- **Existing Pre-Migration Backups:**
  - `F:/cargamebackend_backups/20261218_140910/`
  - `F:/cargamebackend_backups/20261218_141434/`
- **SQLite Backup:** Stop writes or use SQLite's online backup API (`sqlite3` `.backup`) to copy `backend/data/cargame.db` to a timestamped directory outside `backend/data/`.
- **Restore:** Replace `backend/data/cargame.db` with the verified backup file (and remove stale `-wal`/`-shm` files if restoring cold).

## 3. Importing Legacy JSON Accounts

The importer reads `<source>/accounts/*.json` without modifying or deleting source files and skips any account whose `player_id` or `username` already exists in the database.

- **Dry-run (no database writes committed):**
  ```powershell
  python -m backend.database.importer --source backend/data --dry-run
  ```
- **Execute import:**
  ```powershell
  python -m backend.database.importer --source backend/data
  ```

## 4. PostgreSQL (GCP Cloud SQL) Migration Considerations

1. Install PostgreSQL driver: `pip install "psycopg[binary]>=3.2.0,<4.0.0"`.
2. Set `DATABASE_URL=postgresql+psycopg://<user>:<password>@<host>:5432/<dbname>`.
3. Run `python -m alembic upgrade head` against the empty Cloud SQL database.
4. Run `python -m backend.database.importer --source <backup_or_data_dir>` if migrating legacy JSON accounts.
5. `WalletRepository` and `RaceRepository` automatically enable `SELECT ... FOR UPDATE` when the dialect is non-SQLite.
