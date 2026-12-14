"""Domain use cases for ``mlgate_core``."""

from mlgate_core.usecases.config_ops import list_config, reset_config, set_config
from mlgate_core.usecases.keys import add_keys, list_keys, remove_key
from mlgate_core.usecases.machines import (
    onboard_machine,
    reconcile_accounts,
    retire_machine,
    sync_admin_roles,
    sync_machines_from_yaml,
)
from mlgate_core.usecases.occupancy import (
    desktop_control,
    maintenance_control,
    release_machines,
    request_machines,
    wipe_machines,
)
from mlgate_core.usecases.packages import (
    add_package,
    approve_package,
    list_packages,
    reject_package,
    remove_package,
    request_package,
    sync_packages,
)
from mlgate_core.usecases.periodic import (
    poll_events_1m,
    run_1h_tasks,
    run_1m_tasks,
    run_5m_tasks,
    run_7d_reminders,
)
from mlgate_core.usecases.status import (
    get_status_detail,
    get_status_list,
    sync_status_board,
)
from mlgate_core.usecases.users import (
    delete_user,
    process_due_deletions,
    register,
    restore_user,
)

__all__ = [
    "add_keys",
    "add_package",
    "approve_package",
    "delete_user",
    "desktop_control",
    "get_status_detail",
    "get_status_list",
    "list_config",
    "list_keys",
    "list_packages",
    "maintenance_control",
    "onboard_machine",
    "poll_events_1m",
    "process_due_deletions",
    "reconcile_accounts",
    "register",
    "reject_package",
    "release_machines",
    "remove_key",
    "remove_package",
    "request_machines",
    "request_package",
    "reset_config",
    "restore_user",
    "retire_machine",
    "run_1h_tasks",
    "run_1m_tasks",
    "run_5m_tasks",
    "run_7d_reminders",
    "set_config",
    "sync_admin_roles",
    "sync_machines_from_yaml",
    "sync_packages",
    "sync_status_board",
    "wipe_machines",
]
