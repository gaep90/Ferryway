"""Database: engine, models, migrations, pre-migration copies.

Every model module is imported here, so ``Base.metadata`` (migrations, parity test) always
holds all tables whatever is imported first.
"""

from ferryway_central.db import (  # noqa: F401
    models,
    models_alerts,
    models_destinations,
    models_maintenance,
    models_migration,
    models_portainer_backup,
    models_restore,
    models_schedules,
)
