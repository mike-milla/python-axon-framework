# Backward-compat shim -- canonical location: app.core.module.base_module
from app.core.module.base_module import BaseModule  # noqa: F401
from app.core.module.base_service import BaseService  # noqa: F401
from app.core.module.manifest import Manifest  # noqa: F401
from app.core.routing.router import Context, Router  # noqa: F401
from app.core.routing.inject import inject  # noqa: F401
from app.core.logging.log import Log  # noqa: F401
from app.core.routing.responses import (  # noqa: F401
    bad_request, unauthorized, forbidden, not_found,
    conflict, unprocessable, server_error,
)

from app.core.routing.middleware import RequestContext, ResponseContext  # noqa: F401

from app.core.engine.scheduler import Scheduler           # noqa: F401 -- re-exported
from app.core.engine.jobs import Job, JobRunner           # noqa: F401 -- re-exported
from app.core.db.paginator import Paginator               # noqa: F401 -- re-exported
from app.core.routing.rate_limiter import rate_limit      # noqa: F401 -- re-exported
