"""
AppEngine  --  Platform Runtime Host
=====================================
Owns every subsystem. One instance per process.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.core.config.config_manager import ConfigManager
from app.core.engine.container import Container
from app.core.engine.hook_bus import HookBus
from app.core.db.migration_runner import MigrationRunner
from app.core.routing.middleware import MiddlewarePipeline
from app.core.engine.scheduler import Scheduler
from app.core.engine.jobs import JobRunner
from app.core.module.module_loader import ModuleLoader
from app.core.logging.log import Log, configure as _configure_log

logger = logging.getLogger(__name__)

# Set by main.py after boot so services can resolve _engine_instance
_engine_instance: "AppEngine | None" = None

_DEFAULT_DB_URL = "sqlite:///./platform.db"
_MODULES_DIR    = Path(__file__).parent.parent.parent / "modules"
_CONFIG_YAML    = Path(__file__).parent.parent.parent.parent / "config.yaml"
_ENV_FILE       = Path(__file__).parent.parent.parent.parent / ".env"


class AppEngine:

    def __init__(self) -> None:
        self.container = Container()
        self.hooks     = HookBus()
        self.cfg       = ConfigManager()
        self.db        = MigrationRunner()
        self.loader:   ModuleLoader | None = None
        self.pipeline  = MiddlewarePipeline()
        self.scheduler = Scheduler()
        self.jobs      = JobRunner()
        self._booted   = False

    @classmethod
    async def create(
        cls,
        config_yaml: Path | None = None,
        env_file:    Path | None = None,
        modules_dir: Path | None = None,
    ) -> "AppEngine":
        engine = cls()
        await engine._boot(
            config_yaml = config_yaml or _CONFIG_YAML,
            env_file    = env_file    or _ENV_FILE,
            modules_dir = modules_dir or _MODULES_DIR,
        )
        return engine

    async def _boot(self, config_yaml: Path, env_file: Path, modules_dir: Path) -> None:
        if self._booted:
            raise RuntimeError("AppEngine.boot() called twice")

        # 1. Config
        self.cfg.load_root(config_yaml=config_yaml, env_file=env_file)

        # 2. Logging -- configured from platform config before anything else logs
        _configure_log(
            level         = self.cfg.get("platform.log_level", "INFO"),
            fmt           = self.cfg.get("platform.log_format", "pretty"),
            tag_overrides = self.cfg.get("platform.log_tags", {}),
        )
        Log.i("AppEngine", "Platform booting...")

        # 3. Database
        db_url = self.cfg.get("platform.database_url", _DEFAULT_DB_URL)
        self.db.configure(db_url)

        # 4. Core services in container
        self.container.instance("config", self.cfg)
        self.container.instance("hooks",  self.hooks)
        self.container.instance("db",     self.db)
        self.container.instance("engine", self)
        self.container.instance("pipeline", self.pipeline)
        self.container.instance("scheduler", self.scheduler)
        self.container.instance("jobs", self.jobs)
        self.jobs.set_engine(self)

        # 4b. Platform auth — always available, modules can override
        # register() on modules runs AFTER this, so self.override(UserService, X)
        # in any module will replace these defaults cleanly.
        from app.core.auth.services import UserService, TokenService
        self.container.bind(UserService,  singleton=True, owner="platform.auth")
        self.container.bind(TokenService, singleton=True, owner="platform.auth")
        Log.i("AppEngine", "core auth ready (UserService, TokenService)")

        # 4c. Platform mail — auto-detects driver from config
        # Modules replace with self.override(Mailer, MyMailer)
        from app.core.mail.mailer import Mailer, _detect_driver
        _mail_instance = _detect_driver(self.cfg)
        self.container.instance("Mailer", _mail_instance)
        Log.i("AppEngine", "mail ready: %s", type(_mail_instance).__name__)

        # 5. Discover + load modules
        self.loader = ModuleLoader(modules_dir, self)
        modules = self.loader.discover_and_load()

        # 6. register() -- sync, all modules
        for mod in modules:
            Log.d("AppEngine", "registering '%s'", mod.name)
            mod.register()

        # 7. Discover models — registers all tables in SQLAlchemy metadata.
        #    Needed so Alembic (via manage) can detect schema changes.
        #    Migrations are NOT run here — use: python manage migrate
        import app.core.auth.models  # noqa — registers auth_users / auth_tokens
        self.db.discover_models(modules_dir)

        # 8. boot() -- async, all modules
        for mod in modules:
            Log.d("AppEngine", "booting '%s'", mod.name)
            await mod.boot()

        self._booted = True
        names = [m.name for m in modules]
        Log.i("AppEngine", "platform ready -- modules: %s", names)
        await self.scheduler.start()
        await self.jobs.start()
        await self.hooks.emit("platform.booted", {"modules": names})

    def collect_routers(self) -> list:
        """
        Collect all routers from all modules and the platform core.

        For each module, checks three sources in order:
        1. manifest.routes dotted path  → imports that module, finds all Router instances
        2. module.routers (list)        → inline routers on the module class
        3. module.router (single)       → single inline router

        Also mounts platform core routes (auth, etc.) first.
        """
        from app.core.routing.router import Router
        import importlib
        fa_routers = []

        # ── Mount platform core routes first ─────────────────────────────────
        # Collect all Router instances from the auth routes module
        import importlib as _il
        _auth_routes_mod = _il.import_module("app.core.auth.routes")
        for _attr in dir(_auth_routes_mod):
            _obj = getattr(_auth_routes_mod, _attr)
            if isinstance(_obj, Router):
                fa_routers.append(_obj._to_fastapi_router(self, "auth"))
                Log.i("AppEngine", "mounted core auth router prefix=%s routes=%d",
                      _obj.prefix, len(_obj._routes))

        # ── Mount module routes ───────────────────────────────────────────────
        for module in (self.loader.modules if self.loader else []):
            manifest  = self.loader.manifests.get(module.name)
            candidates: list[Router] = []

            # Source 1: manifest.routes dotted path
            if manifest and manifest.routes:
                pkg_path = f"app.modules.{module.name}.{manifest.routes}"
                try:
                    routes_mod = importlib.import_module(pkg_path)
                    # Collect all Router instances exposed at top level of the module
                    for attr_name in dir(routes_mod):
                        obj = getattr(routes_mod, attr_name)
                        if isinstance(obj, Router):
                            candidates.append(obj)
                    Log.i("AppEngine", "loaded routes from '%s' (%d router(s))",
                          pkg_path, len(candidates))
                except ImportError as exc:
                    Log.e("AppEngine", "cannot import routes '%s': %s", pkg_path, exc)

            # Source 2 & 3: inline class-level routers (fallback / supplement)
            single = getattr(module, "router", None)
            multi  = getattr(module, "routers", None)
            if isinstance(single, Router):
                candidates.append(single)
            if isinstance(multi, (list, tuple)):
                candidates.extend(r for r in multi if isinstance(r, Router))

            for r in candidates:
                fa_router = r._to_fastapi_router(self, module.name)
                fa_routers.append(fa_router)
                Log.i("AppEngine", "mounted '%s' prefix=%s routes=%d",
                      module.name, r.prefix, len(r._routes))

        return fa_routers

    async def shutdown(self) -> None:
        if not self._booted or self.loader is None:
            return
        Log.i("AppEngine", "shutting down...")
        await self.hooks.emit("platform.shutting_down", {})
        for mod in reversed(self.loader.modules):
            try:
                Log.d("AppEngine", "shutting down '%s'", mod.name)
                await mod.shutdown()
            except Exception as exc:
                Log.e("AppEngine", "error shutting down '%s'", mod.name, exc=exc)
        self.db.dispose()
        Log.i("AppEngine", "shutdown complete")

    def config(self, key: str, default: Any = None) -> Any:
        return self.cfg.get(key, default)

    def make(self, name: str) -> Any:
        return self.container.make(name)

    def bind(self, name: str, cls: type, *, singleton: bool = True) -> None:
        self.container.bind(name, cls, singleton=singleton)

    def instance(self, name: str, obj: Any) -> None:
        self.container.instance(name, obj)

    def status(self) -> dict:
        return {
            "booted":   self._booted,
            "modules":  [m.name for m in (self.loader.modules if self.loader else [])],
            "services": self.container.all_names(),
            "events":   self.hooks.registered_events(),
            "db_ok":    self.db.ping(),
        }

    def __repr__(self) -> str:
        modules = [m.name for m in (self.loader.modules if self.loader else [])]
        return f"<AppEngine booted={self._booted} modules={modules}>"
