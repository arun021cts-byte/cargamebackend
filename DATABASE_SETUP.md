# Database Setup Guide

## 1. Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `DATABASE_URL` | `sqlite:///F:/cargamebackend/backend/data/cargame.db` | SQLAlchemy connection URL (`sqlite:///...` or `postgresql+psycopg://...`). |
| `DB_ECHO` | `false` | Set `true` / `1` to log SQL statements. |
| `DB_POOL_SIZE` | `5` | Connection pool size (non-SQLite engines). |
| `DB_MAX_OVERFLOW` | `10` | Max overflow connections (non-SQLite engines). |

## 2. Install Dependencies

```powershell
pip install -r requirements.txt
```

## 3. Initialize Local SQLite Database & Run Migrations

```powershell
# Creates backend/data/cargame.db (or target DATABASE_URL) and applies all migrations
python -m alembic upgrade head
```

## 4. Run Tests

```powershell
# Run database foundation tests (isolated temporary SQLite DBs)
python -m pytest tests/test_database_foundation.py -v

# Run existing backend API regression tests
python -m unittest discover -s tests -p "*backend_test.py" -v
```

## 5. Start the Backend Server Locally

```powershell
python backend/server.py --host 127.0.0.1 --port 8765
```
