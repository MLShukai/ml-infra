"""Tests for ``mlgate_core.usecases.config_ops``."""

import pytest

from mlgate_core.errors import ValidationError
from mlgate_core.types import Actor, CoreConfig
from mlgate_core.usecases.config_ops import list_config, reset_config, set_config
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeMachineAgent,
    InMemoryRegistry,
    MemoryNotifier,
    make_machine,
)


class TestConfigOpsUseCases:
    async def test_set_list_reset_and_machine_push(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_machine(
            make_machine("gpu-a", tags=("nvidia", "multigpu", "remote-desktop"))
        )
        registry.upsert_machine(make_machine("gpu-b", tags=("amd",), gpu="amd"))
        admin = Actor(
            "d-admin", has_user_role=True, has_admin_role=True, username="gopadmin"
        )

        # Machine-pushed setting pushes config_set only to affected machines
        res = await set_config(
            admin,
            "notify.expiring_before",
            "30m",
            "tag:nvidia",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert [m for m, ok, _ in res.machines_pushed if ok] == ["gpu-a"]
        assert (
            machine_agent.machine_configs["gpu-a"]["notify_expiring_before_s"] == 1800
        )
        assert machine_agent.machine_configs["gpu-a"]["remote_desktop"] is True
        assert "gpu-b" not in machine_agent.machine_configs
        assert any(
            n.destination == "channel:admin" and n.kind == "config_changed"
            for n in notifier.sent
        )
        assert registry.get_bot_state("next_backup_due_at") is not None

        # Reject conflicting tag override on same machine
        with pytest.raises(ValidationError) as exc:
            await set_config(
                admin,
                "notify.expiring_before",
                "15m",
                "tag:multigpu",
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
            )
        assert "gpu-a" in str(exc.value)

        # Reject min > default
        with pytest.raises(ValidationError):
            await set_config(
                admin,
                "request.min_duration",
                "2d",
                "*",
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
            )

        listed = await list_config(
            admin, "gpu-a", registry=registry, machine_agent=machine_agent
        )
        by_key = {item.key: item for item in listed.items}
        assert by_key["notify.expiring_before"].value == "30m"
        assert by_key["notify.expiring_before"].source_scope == "tag:nvidia"

        reset_res = await reset_config(
            admin,
            "notify.expiring_before",
            "tag:nvidia",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert reset_res.effective_value == "1h"
        assert (
            machine_agent.machine_configs["gpu-a"]["notify_expiring_before_s"] == 3600
        )

        # Pre-existing tag conflict on an unrelated key (kill.term_grace)
        # must not block set_config/reset_config on notify.expiring_before
        registry.set_setting(
            key="kill.term_grace",
            scope="tag:nvidia",
            value="20s",
            updated_by=None,
            updated_at=clock.now(),
        )
        registry.set_setting(
            key="kill.term_grace",
            scope="tag:multigpu",
            value="30s",
            updated_by=None,
            updated_at=clock.now(),
        )
        res_other = await set_config(
            admin,
            "notify.expiring_before",
            "45m",
            "*",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_other.new_value == "45m"
        res_reset_other = await reset_config(
            admin,
            "notify.expiring_before",
            "*",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_reset_other.effective_value == "1h"
