# Modular Monolith Platform

A production-ready runtime host built on FastAPI.  
The platform has **no business logic** — it discovers, loads, and manages self-contained modules.  
Think WordPress core: it knows nothing about plugins but provides everything they need to exist.

---

## Quick Start

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Copy and edit local config
cp .env.example .env

# 3. Run
uvicorn main:app --reload
```

Open **http://localhost:8000/docs** for the interactive API explorer.

---

## Architecture

```
app/
├── core/
│   ├── container.py       ← service registry (bind / make / singleton)
│   ├── hook_bus.py        ← emit / filter / on event system
│   ├── module_loader.py   ← discover → validate → sort → load
│   ├── base_module.py     ← abstract contract every module extends
│   ├── app_model.py       ← base DB model (auto tablename, audit fields)
│   ├── config_manager.py  ← root + per-module config merger
│   ├── migration_runner.py← engine, sessions, schema migrations
│   └── app_engine.py      ← runtime host — owns everything above
│
├── modules/               ← drop any module here; platform finds it
│   └── example_module/    ← reference implementation
│       ├── manifest.py    ← identity, deps, config schema
│       ├── __init__.py    ← Module class + FastAPI router
│       ├── models.py      ← AppModel subclasses
│       ├── services.py    ← business logic
│       ├── hooks.py       ← event / filter handlers
│       └── config.py      ← config key constants (IDE support)
│
├── main.py                ← FastAPI app + lifespan
├── config.yaml            ← root platform config
└── requirements.txt
```

---

## Platform Subsystems

### 1. Service Container (`core/container.py`)

```python
# Bind a class (singleton by default)
app.bind("mailer", MailerService)

# Bind a factory (transient — new instance every call)
app.bind("job", JobRunner, singleton=False)

# Register a pre-built instance
app.instance("redis", redis_client)

# Resolve
mailer = app.make("mailer")
```

### 2. Hook & Filter Bus (`core/hook_bus.py`)

```python
# Fire and forget
await app.hooks.emit("user.created", {"id": 42})

# Pass data through all listeners, get it back modified
title = await app.hooks.filter("post.title", raw_title)

# Register a listener (in any module's boot())
app.hooks.on("user.created", handle_new_user)
app.hooks.on("post.title",   sanitize_title)   # filter handler
```

Listeners can be **sync or async**. Exceptions in one listener don't stop others.

### 3. Database Abstraction (`core/app_model.py` + `core/migration_runner.py`)

```python
# In your module's models.py:
from app.core.app_model import AppModel
from sqlalchemy import Column, String

class Post(AppModel):
    title = Column(String(255), nullable=False)
    # id, created_at, updated_at provided automatically
    # __tablename__ auto-derived: Post → post
```

The platform discovers all `AppModel` subclasses at boot and runs `CREATE TABLE IF NOT EXISTS` for each.  
For production, swap `run_migrations()` for proper Alembic versioned migrations.

Sessions are accessed through context managers:

```python
db = app.make("db")          # MigrationRunner instance
with db.session() as session:
    posts = session.query(Post).all()
```

### 4. Configuration System (`core/config_manager.py`)

Config priority (highest wins): **env vars** > **`.env` file** > **`config.yaml`** > **module defaults**

```python
# In config.yaml
platform:
  database_url: sqlite:///./platform.db

# In manifest.py
config_schema = {"greeting": "Hello", "max_items": 100}

# Override via env var
EXAMPLE_MODULE__GREETING=Hi
PLATFORM__DATABASE_URL=postgresql://...

# Access anywhere
app.config("platform.database_url")
app.config("example_module.greeting", default="Hello")
```

### 5. Lifecycle Management

```
discover → validate → load → register (all) → migrate → boot (all) → running → shutdown (reverse)
```

Each module hooks into only the stages it needs:

```python
class Module(BaseModule):
    def register(self) -> None:
        # Sync. Bind services. No inter-module calls yet.
        self.bind("greeter", GreeterService)

    async def boot(self) -> None:
        # Async. All modules registered. Safe to resolve + hook.
        self.on("user.login", self.handle_login)

    async def shutdown(self) -> None:
        # Cleanup: close connections, flush caches.
        await self.cache.close()
```

---

## Writing a Module

### 1. Create the folder

```
app/modules/my_module/
```

### 2. Write `manifest.py`

```python
name        = "my_module"
version     = "1.0.0"
description = "What this module does."
author      = "You"
requires    = ["example_module"]   # other module names (for load ordering)
provides    = ["my_service"]       # informational
enabled     = True
config_schema = {
    "api_key": "",
    "timeout": 30,
}
```

### 3. Write `__init__.py` — export `Module`

```python
from app.core.base_module import BaseModule

class Module(BaseModule):
    @property
    def name(self) -> str:
        return "my_module"

    def register(self) -> None:
        from .services import MyService
        self.bind("my_service", lambda: MyService(self.app))

    async def boot(self) -> None:
        self.on("some.event", self.handle_event)

    async def handle_event(self, payload):
        ...
```

### 4. (Optional) Add a FastAPI router

```python
from fastapi import APIRouter
router = APIRouter(prefix="/my", tags=["my_module"])

@router.get("/hello")
def hello():
    return {"ok": True}
```

The platform auto-mounts any `router` exported from the module's `__init__.py`.

---

## Platform API Endpoints

| Endpoint | Description |
|---|---|
| `GET /` | Platform info |
| `GET /platform/status` | Modules, services, events, DB health |
| `GET /platform/modules` | Loaded modules list |
| `GET /docs` | Swagger UI |

---

## Configuration Reference

| Key | Default | Description |
|---|---|---|
| `platform.database_url` | `sqlite:///./platform.db` | SQLAlchemy connection string |
| `platform.debug` | `false` | Enable debug output |
| `platform.secret_key` | `change-me` | App secret |
| `platform.log_level` | `INFO` | Logging level |

---

## Switching Databases

```yaml
# config.yaml  — or set the env var PLATFORM__DATABASE_URL
platform:
  database_url: "postgresql://user:pass@localhost:5432/mydb"
```

Install the matching driver:

```bash
pip install psycopg2-binary   # PostgreSQL
pip install pymysql           # MySQL / MariaDB
```

Modules never change — they see the same `AppModel` and `db.session()` API regardless of backend.
