# Backward-compat shim -- canonical location: app.core.db.app_model
from app.core.db.app_model import AppModel, metadata  # noqa: F401
from app.core.db.fields import *  # noqa: F401,F403
