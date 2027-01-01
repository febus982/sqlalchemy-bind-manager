from logging.config import fileConfig

from alembic import context

# Your application's manager. Import the modules containing your models
# too, if this import doesn't.
from myapp.db import sa_manager
from sqlalchemy_bind_manager.alembic import run_migrations

# Logging, configured in alembic.ini
if context.config.config_file_name is not None:
    fileConfig(context.config.config_file_name)

run_migrations(sa_manager)
