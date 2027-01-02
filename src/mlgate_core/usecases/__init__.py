"""Domain use cases for ``mlgate_core``."""

from mlgate_core.usecases.config_ops import list_config, reset_config, set_config
from mlgate_core.usecases.keys import add_keys, list_keys, remove_key
from mlgate_core.usecases.nodes import (
    maintenance_control,
    onboard_node,
    reboot_node,
    rebuild_node_templates,
    retire_node,
    sync_machines_from_yaml,
    wipe_node_extra_pool,
)
from mlgate_core.usecases.periodic import (
    run_1h_tasks,
    run_1m_tasks,
    run_5m_tasks,
    run_template_rebuild_tasks,
)
from mlgate_core.usecases.pve_install import (
    collect_admin_ssh_public_keys,
    handle_pve_firstboot,
    handle_pve_install,
    handle_pve_rescue_report,
    render_pve_answer_toml,
    unlock_node_install,
)
from mlgate_core.usecases.status import (
    classify_node_visual_status,
    get_status_detail,
    get_status_list,
    sync_readme_channel,
    sync_status_board,
)
from mlgate_core.usecases.users import (
    delete_user,
    process_due_deletions,
    register,
    restore_user,
)
from mlgate_core.usecases.vms import (
    change_vm,
    clone_vm,
    desktop_control,
    destroy_vm,
    dispatch_queue,
    extend_vm,
    rename_vm,
    request_vm,
    restart_vm,
    shutdown_vm,
    start_vm,
)

__all__ = [
    "add_keys",
    "change_vm",
    "classify_node_visual_status",
    "clone_vm",
    "collect_admin_ssh_public_keys",
    "delete_user",
    "desktop_control",
    "destroy_vm",
    "dispatch_queue",
    "extend_vm",
    "get_status_detail",
    "get_status_list",
    "handle_pve_firstboot",
    "handle_pve_install",
    "handle_pve_rescue_report",
    "list_config",
    "list_keys",
    "maintenance_control",
    "onboard_node",
    "process_due_deletions",
    "reboot_node",
    "rebuild_node_templates",
    "register",
    "remove_key",
    "rename_vm",
    "render_pve_answer_toml",
    "request_vm",
    "reset_config",
    "restart_vm",
    "restore_user",
    "retire_node",
    "run_1h_tasks",
    "run_1m_tasks",
    "run_5m_tasks",
    "run_template_rebuild_tasks",
    "set_config",
    "shutdown_vm",
    "start_vm",
    "sync_machines_from_yaml",
    "sync_readme_channel",
    "sync_status_board",
    "unlock_node_install",
    "wipe_node_extra_pool",
]
